from __future__ import annotations

import asyncio
import hashlib
import time
import typing
import uuid
from collections.abc import Sequence

from azure.core import MatchConditions
from azure.cosmos import exceptions as cosmos_exceptions
from azure.cosmos.aio import ContainerProxy

from core.queues.message_queue import MessageQueue
from core.queues.model import Message
from core.util import date_util
from core.util.typing_util import JsonObject


class CosmosMessage(Message):
    id: str
    leaseId: str
    etag: str

    @classmethod
    def from_item(cls, item: JsonObject) -> CosmosMessage:
        message = Message.model_validate(
            {
                'command': item['command'],
                'content': item['content'],
                'requestId': item.get('requestId'),
                'postCount': item.get('postCount'),
                'postDate': item.get('postDate'),
                'deduplicationId': item.get('deduplicationId'),
            }
        )
        return cls(
            command=message.command,
            content=message.content,
            requestId=message.requestId,
            postCount=message.postCount,
            postDate=message.postDate,
            deduplicationId=message.deduplicationId,
            id=str(item['id']),
            leaseId=str(item['leaseId']),
            etag=str(item['_etag']),
        )


class CosmosMessageQueue(MessageQueue[CosmosMessage]):
    def __init__(self, container: ContainerProxy, queueName: str, pollIntervalSeconds: float = 1.0, maxAttempts: int = 3, failureRetryDelaySeconds: int = 60) -> None:
        self.container = container
        self.queueName = queueName
        self.pollIntervalSeconds = pollIntervalSeconds
        self.maxAttempts = maxAttempts
        self.failureRetryDelaySeconds = failureRetryDelaySeconds

    @typing.override
    async def connect(self) -> None:
        # The caller supplies a shared ContainerProxy and owns CosmosClient lifecycle.
        return None

    @typing.override
    async def disconnect(self) -> None:
        # The caller supplies a shared ContainerProxy and owns CosmosClient lifecycle.
        return None

    @staticmethod
    def _item_body(message: Message, queueName: str, itemId: str, visibleDate: float, createdDate: float) -> dict[str, object]:
        return {
            'id': itemId,
            'itemType': 'message',
            'queueName': queueName,
            'command': message.command,
            'content': message.content,
            'requestId': message.requestId,
            'postCount': message.postCount,
            'postDate': message.postDate.isoformat() if message.postDate else None,
            'deduplicationId': message.deduplicationId,
            'leaseId': None,
            'visibleDate': visibleDate,
            'createdDate': createdDate,
        }

    @typing.override
    async def send_message(self, message: Message, delaySeconds: int = 0) -> None:
        await self.send_messages(messages=[message], delaySeconds=delaySeconds)

    @typing.override
    async def send_messages(self, messages: Sequence[Message], delaySeconds: int = 0) -> None:
        if not messages:
            return
        now = time.time()
        visibleDate = now + delaySeconds
        for message in messages:
            message.prepare_for_send()
            itemId = uuid.uuid4().hex
            item = self._item_body(message=message, queueName=self.queueName, itemId=itemId, visibleDate=visibleDate, createdDate=now)
            if message.deduplicationId is None:
                # The SDK derives the create partition key from the body's queueName field.
                await self.container.create_item(body=item)
                continue

            deduplicationKey = f'{self.queueName}:{message.deduplicationId}'
            deduplicationItemId = f'dedup-{hashlib.sha256(deduplicationKey.encode()).hexdigest()}'
            deduplicationItem = {
                'id': deduplicationItemId,
                'itemType': 'deduplication',
                'queueName': self.queueName,
                'deduplicationId': message.deduplicationId,
                'messageId': itemId,
            }
            try:
                await self.container.execute_item_batch(
                    batch_operations=[
                        ('create', (deduplicationItem,)),
                        ('create', (item,)),
                    ],
                    partition_key=self.queueName,
                )
            except cosmos_exceptions.CosmosBatchOperationError as exception:
                if exception.error_index != 0 or exception.status_code != 409:  # noqa: PLR2004
                    raise

    @typing.override
    async def get_message(self, expectedProcessingSeconds: int = 300, longPollSeconds: int = 0) -> CosmosMessage | None:
        messages = await self.get_messages(limit=1, expectedProcessingSeconds=expectedProcessingSeconds, longPollSeconds=longPollSeconds)
        return messages[0] if messages else None

    @typing.override
    async def get_messages(self, limit: int = 1, expectedProcessingSeconds: int = 300, longPollSeconds: int = 0) -> list[CosmosMessage]:
        if limit <= 0:
            return []
        deadline = time.monotonic() + longPollSeconds
        while True:
            messages = await self._claim_messages(limit=limit, expectedProcessingSeconds=expectedProcessingSeconds)
            if messages or time.monotonic() >= deadline:
                return messages
            await asyncio.sleep(min(self.pollIntervalSeconds, max(deadline - time.monotonic(), 0)))

    async def _claim_messages(self, limit: int, expectedProcessingSeconds: int) -> list[CosmosMessage]:
        now = time.time()
        query = 'SELECT * FROM c WHERE c.itemType = @itemType AND c.queueName = @queueName AND c.visibleDate <= @now ORDER BY c.createdDate'
        candidates = self.container.query_items(
            query=query,
            parameters=[
                {'name': '@itemType', 'value': 'message'},
                {'name': '@queueName', 'value': self.queueName},
                {'name': '@now', 'value': now},
            ],
            partition_key=self.queueName,
            # Read ahead so ETag conflicts caused by concurrent workers do not unnecessarily
            # under-fill this batch; candidates that another worker claims are skipped.
            max_item_count=max(limit * 2, 10),
        )
        messages: list[CosmosMessage] = []
        async for candidate in candidates:
            item = {key: value for key, value in candidate.items() if not key.startswith('_')}
            # NOTE(krishan711): a visible message that still has a lease was abandoned by its worker, which counts as an attempt
            if candidate.get('leaseId') is not None:
                if (candidate.get('postCount') or 0) >= self.maxAttempts:
                    await self._remove_message_if_unchanged(itemId=candidate['id'], etag=candidate['_etag'], deduplicationId=candidate.get('deduplicationId'))
                    continue
                item['postCount'] = (candidate.get('postCount') or 0) + 1
            leaseId = uuid.uuid4().hex
            item['leaseId'] = leaseId
            item['visibleDate'] = now + expectedProcessingSeconds
            try:
                claimedItem = await self.container.replace_item(
                    item=candidate['id'],
                    body=item,
                    etag=candidate['_etag'],
                    match_condition=MatchConditions.IfNotModified,
                    # The async SDK derives this from the body, but explicitly pass it in
                    # request options so the replace is targeted to this logical partition.
                    request_options={'partitionKey': self.queueName},
                )
            except cosmos_exceptions.CosmosHttpResponseError as exception:
                if exception.status_code == 412:  # noqa: PLR2004
                    continue
                raise
            messages.append(CosmosMessage.from_item(item=claimedItem))
            if len(messages) >= limit:
                break
        return messages

    async def _remove_message(self, itemId: str, etag: str, deduplicationId: str | None) -> None:
        if deduplicationId is None:
            await self.container.delete_item(
                item=itemId,
                partition_key=self.queueName,
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
            )
            return

        deduplicationKey = f'{self.queueName}:{deduplicationId}'
        deduplicationItemId = f'dedup-{hashlib.sha256(deduplicationKey.encode()).hexdigest()}'
        await self.container.execute_item_batch(
            batch_operations=[
                ('delete', (itemId,), {'if_match_etag': etag}),
                ('delete', (deduplicationItemId,)),
            ],
            partition_key=self.queueName,
        )

    async def _remove_message_if_unchanged(self, itemId: str, etag: str, deduplicationId: str | None) -> None:
        try:
            await self._remove_message(itemId=itemId, etag=etag, deduplicationId=deduplicationId)
        except (cosmos_exceptions.CosmosHttpResponseError, cosmos_exceptions.CosmosBatchOperationError) as exception:
            # NOTE(krishan711): 412 means another worker changed the message first, so it now owns it
            if exception.status_code != 412:  # noqa: PLR2004
                raise

    @typing.override
    async def complete_message(self, message: CosmosMessage) -> None:
        await self._remove_message(itemId=message.id, etag=message.etag, deduplicationId=message.deduplicationId)

    async def _reschedule_message(self, message: CosmosMessage, delaySeconds: float, extraOperations: list[dict[str, object]]) -> None:
        try:
            await self.container.patch_item(
                item=message.id,
                partition_key=self.queueName,
                patch_operations=[
                    {'op': 'set', 'path': '/leaseId', 'value': None},
                    {'op': 'set', 'path': '/visibleDate', 'value': time.time() + delaySeconds},
                    {'op': 'set', 'path': '/postCount', 'value': (message.postCount or 0) + 1},
                    {'op': 'set', 'path': '/postDate', 'value': date_util.datetime_from_now().isoformat()},
                    *extraOperations,
                ],
                etag=message.etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except cosmos_exceptions.CosmosHttpResponseError as exception:
            # NOTE(krishan711): 412 means the lease was lost to another worker, which now owns the message
            if exception.status_code != 412:  # noqa: PLR2004
                raise

    @typing.override
    async def retry_message(self, message: CosmosMessage, delaySeconds: int = 0) -> None:
        await self._reschedule_message(message=message, delaySeconds=delaySeconds, extraOperations=[])

    @typing.override
    async def fail_message(self, message: CosmosMessage, errorMessage: str | None) -> bool:
        postCount = message.postCount or 0
        if postCount >= self.maxAttempts:
            # NOTE(krishan711): cosmos keeps no message history, so a message out of attempts is removed like a completed one
            await self._remove_message_if_unchanged(itemId=message.id, etag=message.etag, deduplicationId=message.deduplicationId)
            return False
        await self._reschedule_message(message=message, delaySeconds=self.failureRetryDelaySeconds * postCount, extraOperations=[{'op': 'set', 'path': '/lastError', 'value': errorMessage}])
        return True

    @typing.override
    async def extend_message_lease(self, message: CosmosMessage, expectedProcessingSeconds: int) -> bool:
        try:
            updatedItem = await self.container.patch_item(
                item=message.id,
                partition_key=self.queueName,
                patch_operations=[{'op': 'set', 'path': '/visibleDate', 'value': time.time() + expectedProcessingSeconds}],
                etag=message.etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except cosmos_exceptions.CosmosHttpResponseError as exception:
            if exception.status_code == 412:  # noqa: PLR2004
                return False
            raise
        # NOTE(krishan711): the patch changes the etag so later calls must use the new one to prove they still hold the lease
        message.etag = str(updatedItem['_etag'])
        return True

    @typing.override
    async def release_message(self, message: CosmosMessage) -> None:
        try:
            await self.container.patch_item(
                item=message.id,
                partition_key=self.queueName,
                patch_operations=[
                    {'op': 'set', 'path': '/leaseId', 'value': None},
                    {'op': 'set', 'path': '/visibleDate', 'value': time.time()},
                ],
                etag=message.etag,
                match_condition=MatchConditions.IfNotModified,
            )
        except cosmos_exceptions.CosmosHttpResponseError as exception:
            # NOTE(krishan711): 412 means another worker now owns the message and 404 that it was already completed
            if exception.status_code not in {404, 412}:
                raise

    @typing.override
    async def delete_expired_messages(self) -> int:
        # NOTE(krishan711): cosmos keeps no message history, completed messages are removed straight away
        return 0

    @typing.override
    async def get_message_count(self) -> int:
        counts = self.container.query_items(
            query='SELECT COUNT(1) AS messageCount FROM c WHERE c.itemType = @itemType AND c.queueName = @queueName AND c.visibleDate <= @now',
            parameters=[
                {'name': '@itemType', 'value': 'message'},
                {'name': '@queueName', 'value': self.queueName},
                {'name': '@now', 'value': time.time()},
            ],
            partition_key=self.queueName,
        )
        return sum([int(item['messageCount']) async for item in counts])

    @typing.override
    async def get_inflight_message_count(self) -> int:
        counts = self.container.query_items(
            query='SELECT COUNT(1) AS messageCount FROM c WHERE c.itemType = @itemType AND c.queueName = @queueName AND c.leaseId != null AND c.visibleDate > @now',
            parameters=[
                {'name': '@itemType', 'value': 'message'},
                {'name': '@queueName', 'value': self.queueName},
                {'name': '@now', 'value': time.time()},
            ],
            partition_key=self.queueName,
        )
        return sum([int(item['messageCount']) async for item in counts])
