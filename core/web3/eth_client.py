import asyncio
import contextlib
import typing
from collections.abc import Mapping
from collections.abc import Sequence

from eth_typing import ABI
from eth_typing import ABIFunction
from eth_typing import ChecksumAddress
from pydantic import BaseModel
from web3 import Web3
from web3._utils import method_formatters
from web3._utils.rpc_abi import RPC
from web3.types import BlockData
from web3.types import FilterParams
from web3.types import HexBytes
from web3.types import HexStr
from web3.types import LogReceipt
from web3.types import TxData
from web3.types import TxParams
from web3.types import TxReceipt
from web3.types import Wei

from core import logging
from core.exceptions import BadRequestException
from core.exceptions import ClientException
from core.exceptions import KibaException
from core.exceptions import NotFoundException
from core.exceptions import ServerException
from core.exceptions import TooManyRequestsException
from core.requester import Requester
from core.requester.requester import RequesterTimeoutException
from core.requester.requester import ResponseException
from core.util import chain_util
from core.util import json_util
from core.util.chain_util import AbiValue
from core.util.typing_util import JsonList
from core.util.typing_util import JsonObject
from core.util.typing_util import UntypedValue
from core.web3.multicall3 import CHAIN_ID_MULTICALL3_ADDRESS_MAP
from core.web3.multicall3 import MULTICALL3_ABI

# NOTE(krishan711): decoded call results, whose types come from the ABI at runtime
ListAny = list[UntypedValue]


class EncodedCall(BaseModel):
    toAddress: str
    value: int = 0
    data: str = '0x'


class ContractCall(BaseModel):
    toAddress: str
    functionName: str
    contractAbi: ABI
    arguments: dict[str, AbiValue] | None = None
    fromAddress: str | None = None


class TransactionFailedException(KibaException):
    def __init__(self, transactionReceipt: TxReceipt) -> None:
        super().__init__(message='Transaction failed')
        self.transactionReceipt = transactionReceipt

    @typing.override
    def to_dict(self) -> JsonObject:
        output = super().to_dict()
        typing.cast(JsonObject, output['fields'])['transactionReceipt'] = json_util.loads(json_util.dumps(self.transactionReceipt))
        return output


class RpcServerException(ServerException):
    def __init__(self, message: str | None = None, statusCode: int = 500) -> None:
        super().__init__(message=message or 'RPC Server Error', statusCode=statusCode)


class EthClientInterface:
    def __init__(self, web3Connection: Web3, chainId: int, isTestnet: bool = False) -> None:
        self.w3 = web3Connection
        self.chainId = chainId
        self.isTestnet = isTestnet

    async def get_latest_block_number(self) -> int:
        raise NotImplementedError

    async def get_block(self, blockNumber: int, shouldHydrateTransactions: bool = False) -> BlockData:
        raise NotImplementedError

    async def get_block_uncle_count(self, blockNumber: int) -> int:
        raise NotImplementedError

    async def get_transaction(self, transactionHash: str) -> TxData:
        raise NotImplementedError

    async def get_transaction_receipt(self, transactionHash: str) -> TxReceipt:
        raise NotImplementedError

    async def get_log_entries(self, topics: list[str] | None = None, startBlockNumber: int | None = None, endBlockNumber: int | None = None, address: str | None = None) -> list[LogReceipt]:
        raise NotImplementedError

    async def call(self, contractCall: ContractCall, blockNumber: int | None = None) -> ListAny:
        raise NotImplementedError

    async def fill_transaction_params(
        self,
        params: TxParams,
        fromAddress: str,
        nonce: int | None = None,
        gas: int | None = None,
        maxFeePerGas: int | None = None,
        maxPriorityFeePerGas: int | None = None,
        chainId: int | None = None,
    ) -> TxParams:
        raise NotImplementedError

    async def send_raw_transaction(self, transactionData: str) -> str:
        raise NotImplementedError

    async def call_function_by_name(
        self,
        toAddress: str,
        contractAbi: ABI,
        functionName: str,
        fromAddress: str | None = None,
        arguments: Mapping[str, AbiValue] | None = None,
        blockNumber: int | None = None,
    ) -> ListAny:
        return await self.call(
            contractCall=ContractCall(
                toAddress=toAddress,
                functionName=functionName,
                contractAbi=contractAbi,
                arguments=arguments,
                fromAddress=fromAddress,
            ),
            blockNumber=blockNumber,
        )

    async def call_function(
        self,
        toAddress: str,
        contractAbi: ABI,
        functionAbi: ABIFunction,
        fromAddress: str | None = None,
        arguments: Mapping[str, AbiValue] | None = None,
        blockNumber: int | None = None,
    ) -> ListAny:
        return await self.call(
            contractCall=ContractCall(
                toAddress=toAddress,
                functionName=functionAbi['name'],
                contractAbi=contractAbi,
                arguments=arguments,
                fromAddress=fromAddress,
            ),
            blockNumber=blockNumber,
        )

    async def send_transaction(
        self,
        toAddress: str,
        # TODO(krishan711): remove on major bump
        contractAbi: ABI,  # noqa: ARG002
        functionAbi: ABIFunction,
        privateKey: str,
        fromAddress: str,
        nonce: int | None = None,
        gas: int | None = None,
        maxFeePerGas: int | None = None,
        maxPriorityFeePerGas: int | None = None,
        arguments: Mapping[str, AbiValue] | None = None,
        chainId: int | None = None,
    ) -> str:
        params: TxParams = {
            'to': chain_util.normalize_address(value=toAddress),
            'from': chain_util.normalize_address(value=fromAddress),
            'data': chain_util.encode_transaction_data(functionAbi=functionAbi, arguments=arguments),
        }
        params = await self.fill_transaction_params(
            params=params,
            fromAddress=fromAddress,
            nonce=nonce,
            gas=gas,
            maxFeePerGas=maxFeePerGas,
            maxPriorityFeePerGas=maxPriorityFeePerGas,
            chainId=chainId or self.chainId,
        )
        signedParams = self.w3.eth.account.sign_transaction(transaction_dict=params, private_key=privateKey)
        output = await self.send_raw_transaction(transactionData=signedParams.raw_transaction.hex())
        return output

    async def send_transaction_by_name(
        self,
        toAddress: str,
        contractAbi: ABI,
        functionName: str,
        privateKey: str,
        fromAddress: str,
        nonce: int | None = None,
        gas: int | None = None,
        maxFeePerGas: int | None = None,
        maxPriorityFeePerGas: int | None = None,
        arguments: Mapping[str, AbiValue] | None = None,
        chainId: int | None = None,
    ) -> str:
        functionAbi = chain_util.find_abi_by_name_args(contractAbi=contractAbi, functionName=functionName, arguments=arguments)
        return await self.send_transaction(
            toAddress=toAddress,
            contractAbi=contractAbi,
            functionAbi=functionAbi,
            privateKey=privateKey,
            fromAddress=fromAddress,
            nonce=nonce,
            gas=gas,
            maxFeePerGas=maxFeePerGas,
            maxPriorityFeePerGas=maxPriorityFeePerGas,
            arguments=arguments,
            chainId=chainId or self.chainId,
        )

    async def wait_for_transaction_receipt(self, transactionHash: str, sleepSeconds: int = 2, maxWaitSeconds: int = 120, raiseOnFailure: bool = True) -> TxReceipt:
        startTime = asyncio.get_event_loop().time()
        while True:
            try:
                transactionReceipt = await self.get_transaction_receipt(transactionHash=transactionHash)
            except NotFoundException:
                pass
            else:
                break
            currentTime = asyncio.get_event_loop().time()
            if currentTime - startTime >= maxWaitSeconds:
                raise TimeoutError(f'Transaction receipt not found after {maxWaitSeconds} seconds')
            await asyncio.sleep(sleepSeconds)
        if raiseOnFailure and transactionReceipt['status'] == 0:
            raise TransactionFailedException(transactionReceipt=transactionReceipt)
        return transactionReceipt

    async def multicall(self, contractCalls: list[ContractCall], shouldUseMulticall3: bool = True, blockNumber: int | None = None, shouldAllowFailures: bool = False) -> list[ListAny]:
        # NOTE: when shouldAllowFailures=True, a call that reverts on-chain does not fail the whole batch -
        # its slot in the returned list is [None] instead of a decoded value. Callers must check for that per-slot.
        multicall3Address = CHAIN_ID_MULTICALL3_ADDRESS_MAP.get(self.chainId) if shouldUseMulticall3 else None
        if not multicall3Address or not shouldUseMulticall3:
            results = await asyncio.gather(*[self.call(contractCall=contractCall, blockNumber=blockNumber) for contractCall in contractCalls])
            return results
        multicallResponse = await self.call_function_by_name(
            toAddress=multicall3Address,
            contractAbi=MULTICALL3_ABI,
            functionName='aggregate3',
            arguments={
                'calls': [
                    {'target': contractCall.toAddress, 'allowFailure': shouldAllowFailures, 'callData': chain_util.encode_transaction_data_by_name(contractAbi=contractCall.contractAbi, functionName=contractCall.functionName, arguments=contractCall.arguments)}
                    for contractCall in contractCalls
                ]
            },
            blockNumber=blockNumber,
        )
        multicallResults = multicallResponse[0]
        decodedResults: list[ListAny] = []
        for contractCall, (success, returnData) in zip(contractCalls, multicallResults, strict=False):
            if not success:
                decodedResults.append([None])
                continue
            functionAbi = chain_util.find_abi_by_name_args(contractAbi=contractCall.contractAbi, functionName=contractCall.functionName, arguments=contractCall.arguments)
            decodedValue = chain_util.decode_function_result(functionAbi=functionAbi, resultData=returnData)
            decodedResults.append(decodedValue)
        return decodedResults


class Web3EthClient(EthClientInterface):
    def __init__(self, web3Connection: Web3, chainId: int, isTestnet: bool = False) -> None:
        super().__init__(web3Connection=web3Connection, chainId=chainId, isTestnet=isTestnet)

    @typing.override
    async def get_latest_block_number(self) -> int:
        return self.w3.eth.block_number

    @typing.override
    async def get_block(self, blockNumber: int, shouldHydrateTransactions: bool = False) -> BlockData:
        return self.w3.eth.get_block(blockNumber, shouldHydrateTransactions)

    @typing.override
    async def get_block_uncle_count(self, blockNumber: int) -> int:
        # NOTE(krishan711): web3 v8 removed the uncle methods so count them from the block
        block = self.w3.eth.get_block(blockNumber)
        return len(block.get('uncles', []))

    async def get_transaction_count(self, address: str) -> int:
        return self.w3.eth.get_transaction_count(chain_util.normalize_address_checksum(value=address))

    @typing.override
    async def get_transaction(self, transactionHash: str) -> TxData:
        return self.w3.eth.get_transaction(typing.cast(HexStr, transactionHash))

    @typing.override
    async def get_transaction_receipt(self, transactionHash: str) -> TxReceipt:
        return self.w3.eth.get_transaction_receipt(typing.cast(HexStr, transactionHash))

    @typing.override
    async def get_log_entries(
        self,
        topics: list[str] | None = None,
        startBlockNumber: int | None = None,
        endBlockNumber: int | None = None,
        address: str | None = None,
    ) -> list[LogReceipt]:
        params: FilterParams = {}
        if startBlockNumber is not None:
            params['fromBlock'] = startBlockNumber
        if endBlockNumber is not None:
            params['toBlock'] = endBlockNumber
        if topics is not None:
            params['topics'] = topics
        if address is not None:
            params['address'] = typing.cast(ChecksumAddress, address)
        contractFilter = self.w3.eth.filter(params)
        return contractFilter.get_all_entries()


class RestEthClient(EthClientInterface):
    # NOTE(krishan711): find docs at https://eth.wiki/json-rpc/API
    def __init__(
        self,
        url: str,
        requester: Requester,
        chainId: int,
        isTestnet: bool = False,
        shouldBackoffRetryOnRateLimit: bool = True,
        retryLimit: int = 10,
        maxConcurrentRequestCount: int | None = None,
        semaphore: asyncio.Semaphore | None = None,
        timeoutSeconds: int = 10,
    ) -> None:
        super().__init__(web3Connection=Web3(), chainId=chainId, isTestnet=isTestnet)
        self.url = url
        self.requester = requester
        self.timeoutSeconds = timeoutSeconds
        self.shouldBackoffRetryOnRateLimit = shouldBackoffRetryOnRateLimit
        self.retryLimit = retryLimit
        # NOTE(krishan711): pass the same semaphore to several clients to cap their combined concurrent requests, or set maxConcurrentRequestCount to cap just this client
        if semaphore is None and maxConcurrentRequestCount is not None:
            semaphore = asyncio.Semaphore(maxConcurrentRequestCount)
        self.semaphore = semaphore
        self.w3 = Web3()

    @staticmethod
    def _hex_to_int(value: str) -> int:
        return int(value, 16)

    async def make_request(self, method: str, params: Sequence[object] | None = None) -> JsonObject:
        async with self.semaphore or contextlib.nullcontext():
            retryCount = 0
            initialBackoffSeconds = 1.0
            responseDict: JsonObject = {}
            while True:
                try:
                    # NOTE(krishan711): params are json values, but typed as objects so TypedDicts like TxParams can be passed
                    response = await self.requester.post_json(
                        url=self.url,
                        dataDict={'jsonrpc': '2.0', 'method': method, 'params': typing.cast(JsonList, params or []), 'id': None},
                        timeout=self.timeoutSeconds,
                    )
                    responseDict = typing.cast(JsonObject, response.json())
                    if responseDict.get('error'):
                        error = typing.cast(JsonObject, responseDict['error'])
                        errorMessage = typing.cast(str | None, error.get('message') or error.get('details')) or json_util.dumps(error)
                        raise BadRequestException(message=errorMessage)
                except ClientException as exception:
                    # NOTE(krishan711): this is just here to debug 429s from coinbase, remove when done
                    logging.info(f'caught exception on make_request: {exception!s}')
                    exceptionMessage = exception.message or ''
                    if (
                        isinstance(exception, TooManyRequestsException)
                        # NOTE(krishan711): sometimes coinbase returns an error message with 200 status
                        or 'over rate limit' in exceptionMessage
                        or '429 Too Many Requests' in exceptionMessage
                    ):
                        if not self.shouldBackoffRetryOnRateLimit or retryCount >= self.retryLimit:
                            raise
                        retryCount += 1
                        exponentialBackoffSeconds = initialBackoffSeconds * (2 ** (retryCount - 1))
                        logging.info(f'Retrying {method} after {exponentialBackoffSeconds} seconds due to rate limit exceeded: {exception!s}')
                        await asyncio.sleep(exponentialBackoffSeconds)
                        continue
                    raise
                except (ServerException, ResponseException) as exception:
                    # NOTE(krishan711): timeouts are raised from the requester rather than the node so they keep their own type
                    if isinstance(exception, RequesterTimeoutException) or exception.statusCode < 500:  # noqa: PLR2004
                        raise
                    raise RpcServerException(message=exception.message, statusCode=exception.statusCode) from exception
                return responseDict

    @typing.override
    async def get_latest_block_number(self) -> int:
        response = await self.make_request(method='eth_blockNumber')
        if response['result'] is None:
            raise NotFoundException
        return typing.cast(int, method_formatters.PYTHONIC_RESULT_FORMATTERS[RPC.eth_blockNumber](response['result']))

    async def get_safe_block_number(self) -> int:
        response = await self.make_request(method='eth_getBlockByNumber', params=['safe', False])
        if response['result'] is None:
            raise NotFoundException
        return int(typing.cast(str, typing.cast(JsonObject, response['result'])['number']), 16)

    async def get_latest_block(self, shouldHydrateTransactions: bool = False) -> BlockData:
        response = await self.make_request(method='eth_getBlockByNumber', params=['latest', shouldHydrateTransactions])
        if response['result'] is None:
            raise NotFoundException
        if self.isTestnet:
            # NOTE(krishan711): In testnet strip out the extra data as done by web3
            # https://web3py.readthedocs.io/en/stable/middleware.html#why-is-geth-poa-middleware-necessary
            typing.cast(JsonObject, response['result'])['extraData'] = HexBytes('0').hex()
        return typing.cast(BlockData, method_formatters.PYTHONIC_RESULT_FORMATTERS[RPC.eth_getBlockByNumber](response['result']))

    @typing.override
    async def get_block(self, blockNumber: int, shouldHydrateTransactions: bool = False) -> BlockData:
        response = await self.make_request(method='eth_getBlockByNumber', params=[hex(blockNumber), shouldHydrateTransactions])
        if response['result'] is None:
            raise NotFoundException
        if self.isTestnet:
            # NOTE(krishan711): In testnet strip out the extra data as done by web3
            # https://web3py.readthedocs.io/en/stable/middleware.html#why-is-geth-poa-middleware-necessary
            typing.cast(JsonObject, response['result'])['extraData'] = HexBytes('0').hex()
        return typing.cast(BlockData, method_formatters.PYTHONIC_RESULT_FORMATTERS[RPC.eth_getBlockByNumber](response['result']))

    @typing.override
    async def get_block_uncle_count(self, blockNumber: int) -> int:
        response = await self.make_request(method='eth_getUncleCountByBlockNumber', params=[hex(blockNumber)])
        if response['result'] is None:
            raise NotFoundException
        return int(typing.cast(str, response['result']), 16)

    async def get_transaction_count(self, address: str) -> int:
        response = await self.make_request(method='eth_getTransactionCount', params=[address, 'latest'])
        if response['result'] is None:
            raise NotFoundException
        return typing.cast(int, method_formatters.PYTHONIC_RESULT_FORMATTERS[RPC.eth_getTransactionCount](response['result']))

    @typing.override
    async def get_transaction(self, transactionHash: str) -> TxData:
        response = await self.make_request(method='eth_getTransactionByHash', params=[transactionHash])
        if response['result'] is None:
            raise NotFoundException
        return typing.cast(TxData, method_formatters.PYTHONIC_RESULT_FORMATTERS[RPC.eth_getTransactionByHash](response['result']))

    @typing.override
    async def get_transaction_receipt(self, transactionHash: str) -> TxReceipt:
        response = await self.make_request(method='eth_getTransactionReceipt', params=[transactionHash])
        if response['result'] is None:
            raise NotFoundException
        return typing.cast(TxReceipt, method_formatters.PYTHONIC_RESULT_FORMATTERS[RPC.eth_getTransactionReceipt](response['result']))

    async def get_code(self, address: str, blockNumber: int | None = None) -> str:
        response = await self.make_request(method='eth_getCode', params=[address, hex(blockNumber) if blockNumber is not None else 'latest'])
        return str(response.get('result', '0x'))

    async def get_balance(self, address: str, blockNumber: int | None = None) -> int:
        response = await self.make_request(method='eth_getBalance', params=[address, hex(blockNumber) if blockNumber is not None else 'latest'])
        return int(typing.cast(str, response['result']), 16)

    async def get_storage_at(self, address: str, position: str, blockNumber: int | None = None) -> str:
        response = await self.make_request(method='eth_getStorageAt', params=[address, position, hex(blockNumber) if blockNumber is not None else 'latest'])
        return str(response['result'])

    @typing.override
    async def get_log_entries(
        self,
        topics: list[str] | None = None,
        startBlockNumber: int | None = None,
        endBlockNumber: int | None = None,
        address: str | None = None,
    ) -> list[LogReceipt]:
        params: JsonObject = {
            'fromBlock': 'earliest',
        }
        if topics:
            params['topics'] = topics
        if startBlockNumber:
            params['fromBlock'] = hex(startBlockNumber)
        if endBlockNumber:
            params['toBlock'] = hex(endBlockNumber)
        if address:
            params['address'] = address
        response = await self.make_request(method='eth_getLogs', params=[params])
        return typing.cast(list[LogReceipt], method_formatters.PYTHONIC_RESULT_FORMATTERS[RPC.eth_getLogs](response['result']))

    @typing.override
    async def call(
        self,
        contractCall: ContractCall,
        blockNumber: int | None = None,
    ) -> ListAny:
        params = {
            'from': contractCall.fromAddress or '0x0000000000000000000000000000000000000000',
            'to': contractCall.toAddress,
            'data': chain_util.encode_transaction_data_by_name(contractAbi=contractCall.contractAbi, functionName=contractCall.functionName, arguments=contractCall.arguments),
        }
        functionAbi = chain_util.find_abi_by_name_args(contractAbi=contractCall.contractAbi, functionName=contractCall.functionName, arguments=contractCall.arguments)
        response = await self.make_request(method='eth_call', params=[params, hex(blockNumber) if blockNumber is not None else 'latest'])
        decodedResponse = chain_util.decode_function_result(functionAbi=functionAbi, resultData=HexBytes(typing.cast(str, response['result'])))
        return decodedResponse

    async def get_max_priority_fee_per_gas(self) -> int:
        response = await self.make_request(method='eth_maxPriorityFeePerGas')
        maxPriorityFeePerGas = int(typing.cast(str, response['result']), 16)
        return maxPriorityFeePerGas

    async def get_max_fee_per_gas(self, maxPriorityFeePerGas: int | str) -> int:
        response = await self.make_request(method='eth_getBlockByNumber', params=['pending', False])
        baseFeePerGas = int(typing.cast(str, typing.cast(JsonObject, response['result'])['baseFeePerGas']), 16)
        intMaxPriorityFeePerGas: int = typing.cast(Wei, int(maxPriorityFeePerGas, 16)) if isinstance(maxPriorityFeePerGas, str) else maxPriorityFeePerGas
        maxFeePerGas = baseFeePerGas + intMaxPriorityFeePerGas
        return maxFeePerGas

    @typing.override
    async def fill_transaction_params(
        self,
        params: TxParams,
        fromAddress: str,
        nonce: int | None = None,
        gas: int | None = None,
        maxFeePerGas: int | None = None,
        maxPriorityFeePerGas: int | None = None,
        chainId: int | None = None,
    ) -> TxParams:
        if 'chainId' not in params:
            if chainId is None:
                chainId = self.chainId
            params['chainId'] = hex(chainId)  # type: ignore[typeddict-item, ty:invalid-assignment]
        if 'nonce' not in params:
            if nonce is None:
                nonce = await self.get_transaction_count(address=fromAddress)
            params['nonce'] = hex(nonce)  # type: ignore[typeddict-item, ty:invalid-assignment]
        if 'gas' not in params:
            if gas is None:
                response = await self.make_request(method='eth_estimateGas', params=[params])
                gas = int(typing.cast(str, response['result']), 16)
            params['gas'] = hex(gas)  # type: ignore[typeddict-item, ty:invalid-assignment]
        if 'gasPrice' not in params:
            if 'maxPriorityFeePerGas' not in params:
                if maxPriorityFeePerGas is None:
                    maxPriorityFeePerGas = await self.get_max_priority_fee_per_gas()
                params['maxPriorityFeePerGas'] = hex(maxPriorityFeePerGas)
            if 'maxFeePerGas' not in params:
                if maxFeePerGas is None:
                    maxFeePerGas = await self.get_max_fee_per_gas(maxPriorityFeePerGas=params['maxPriorityFeePerGas'])
                params['maxFeePerGas'] = hex(maxFeePerGas)
        return params

    @typing.override
    async def send_raw_transaction(self, transactionData: str) -> str:
        if not transactionData.startswith('0x'):
            transactionData = '0x' + transactionData
        response = await self.make_request(method='eth_sendRawTransaction', params=[transactionData])
        return typing.cast(str, response['result'])
