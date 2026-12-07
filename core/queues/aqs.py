from __future__ import annotations

import asyncio
import typing
from collections.abc import Sequence

from azure.core.exceptions import HttpResponseError
from azure.storage.queue import QueueMessage as RawAqsMessage
from azure.storage.queue import StorageErrorCode
from azure.storage.queue.aio import QueueClient

from core.exceptions import InternalServerErrorException
from core.queues.message_queue import MessageQueue
from core.queues.model import Message
from core.util import list_util

AQS_RETRY_HOLD_SECONDS = 60


class AqsMessage(Message):
    aqsId: str
    popReceipt: str | None

    @classmethod
    def from_aqs_message(cls, aqsMessage: RawAqsMessage) -> AqsMessage:
        message = Message.model_validate_json(aqsMessage.content)
        return cls(
            command=message.command,
            content=message.content,
            requestId=message.requestId,
            postCount=message.postCount,
            postDate=message.postDate,
            deduplicationId=message.deduplicationId,
            aqsId=aqsMessage.id,
            popReceipt=aqsMessage.pop_receipt,
        )


class AqsMessageQueue(MessageQueue[AqsMessage]):
    def __init__(self, storageAccountName: str, storageAccountKey: str, queueName: str, endpointUrl: str | None = None) -> None:
        self._storageAccountName = storageAccountName
        self._storageAccountKey = storageAccountKey
        self.queueName = queueName
        self.endpointUrl = endpointUrl
        self._aqsClient: QueueClient | None = None

    @typing.override
    async def connect(self) -> None:
        connectionString = f'DefaultEndpointsProtocol=https;AccountName={self._storageAccountName};AccountKey={self._storageAccountKey}'
        if self.endpointUrl:
            connectionString += f';QueueEndpoint={self.endpointUrl}'
        self._aqsClient = QueueClient.from_connection_string(conn_str=connectionString, queue_name=self.queueName)
        if not self._aqsClient:
            raise InternalServerErrorException('Failed to connect to queue')
        await self._aqsClient.get_queue_properties()

    @typing.override
    async def disconnect(self) -> None:
        if not self._aqsClient:
            return
        await self._aqsClient.close()
        self._aqsClient = None

    @typing.override
    async def send_message(self, message: Message, delaySeconds: int = 0) -> None:
        if not self._aqsClient:
            raise InternalServerErrorException('You need to call .connect() before trying to send messages')
        message.prepare_for_send()
        await self._aqsClient.send_message(visibility_timeout=delaySeconds, content=message.model_dump_json())

    @typing.override
    async def send_messages(self, messages: Sequence[Message], delaySeconds: int = 0) -> None:
        if not self._aqsClient:
            raise InternalServerErrorException('You need to call .connect() before trying to send messages')
        for messageChunk in list_util.generate_chunks(lst=messages, chunkSize=10):
            await asyncio.gather(*[self.send_message(message=message, delaySeconds=delaySeconds) for message in messageChunk])

    @typing.override
    async def get_message(self, expectedProcessingSeconds: int = 300, longPollSeconds: int = 0) -> AqsMessage | None:
        if not self._aqsClient:
            raise InternalServerErrorException('You need to call .connect() before trying to send messages')
        message = await self._aqsClient.receive_message(visibility_timeout=expectedProcessingSeconds, timeout=longPollSeconds)
        aqsMessage = AqsMessage.from_aqs_message(aqsMessage=message) if message else None
        return aqsMessage

    @typing.override
    async def get_messages(self, limit: int = 1, expectedProcessingSeconds: int = 300, longPollSeconds: int = 0) -> list[AqsMessage]:
        if not self._aqsClient:
            raise InternalServerErrorException('You need to call .connect() before trying to get messages')
        messagesIterator = self._aqsClient.receive_messages(messages_per_page=min(limit, 10), max_messages=limit, visibility_timeout=expectedProcessingSeconds, timeout=longPollSeconds)
        aqsMessages = [AqsMessage.from_aqs_message(aqsMessage=message) async for message in messagesIterator]
        return aqsMessages

    @typing.override
    async def complete_message(self, message: AqsMessage) -> None:
        if not self._aqsClient:
            raise InternalServerErrorException('You need to call .connect() before trying to complete messages')
        await self._aqsClient.delete_message(message=message.aqsId, pop_receipt=message.popReceipt)

    @typing.override
    async def retry_message(self, message: AqsMessage, delaySeconds: int = 0) -> None:
        # NOTE(krishan711): check the lease is still held before re-sending, otherwise another worker owns the message and re-sending would duplicate it
        if not await self.extend_message_lease(message=message, expectedProcessingSeconds=AQS_RETRY_HOLD_SECONDS):
            return
        await self.send_message(message=message, delaySeconds=delaySeconds)
        await self.complete_message(message=message)

    @typing.override
    async def fail_message(self, message: AqsMessage, errorMessage: str | None) -> bool:
        # NOTE(krishan711): the message reappears after its visibility timeout
        return False

    @typing.override
    async def extend_message_lease(self, message: AqsMessage, expectedProcessingSeconds: int) -> bool:
        if not self._aqsClient:
            raise InternalServerErrorException('You need to call .connect() before trying to extend message leases')
        try:
            updatedMessage = await self._aqsClient.update_message(message=message.aqsId, pop_receipt=message.popReceipt, visibility_timeout=expectedProcessingSeconds)
        except HttpResponseError as exception:
            if getattr(exception, 'error_code', None) in {StorageErrorCode.POP_RECEIPT_MISMATCH, StorageErrorCode.MESSAGE_NOT_FOUND}:
                return False
            raise
        # NOTE(krishan711): azure invalidates the old pop receipt on every update so later calls must use the new one
        message.popReceipt = updatedMessage.pop_receipt
        return True

    @typing.override
    async def release_message(self, message: AqsMessage) -> None:
        # NOTE(krishan711): a message whose lease was already lost is left alone
        await self.extend_message_lease(message=message, expectedProcessingSeconds=0)

    @typing.override
    async def delete_expired_messages(self) -> int:
        # NOTE(krishan711): azure deletes messages when they are completed and expires the rest itself
        return 0

    @typing.override
    async def get_message_count(self) -> int:
        if not self._aqsClient:
            raise InternalServerErrorException('You need to call .connect() before trying to count messages')
        properties = await self._aqsClient.get_queue_properties()
        return int(properties.approximate_message_count or 0)

    @typing.override
    async def get_inflight_message_count(self) -> int:
        raise NotImplementedError('Azure Storage Queues do not expose an in-flight message count')
