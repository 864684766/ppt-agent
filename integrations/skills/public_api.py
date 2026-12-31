"""执行获准的公开 HTTPS GET 查询，不发送宿主凭据，不跟随重定向。"""

import asyncio
from ipaddress import ip_address, ip_network
import json
import logging
import re
import socket
from urllib.parse import parse_qsl, urlsplit

import httpx

from diagnostics.operation_logging import log_operation
from models.skills.skill_decision import SkillNextAction


logger = logging.getLogger(__name__)


async def _resolve_api_host(host: str) -> str:
    """仅解析公网域名。兼容本机已启用的 Fake-IP 虚拟网卡，拒绝直接指定保留地址。"""
    if not re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,63}", host):
        raise ValueError("接口必须使用完整域名。")
    loop = asyncio.get_running_loop()
    records = await loop.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [ip_address(record[4][0]) for record in records]
    if addresses and all(addr.is_global and not addr.is_multicast for addr in addresses):
        return str(addresses[0])
    # 部分 VPN 将域名映射到虚拟网段。仅当本机确实从该网卡路由时接受映射，仍校验原域名 TLS。
    virtual = ip_network("198.18.0.0/16")
    if addresses and all(addr in virtual and 1 < int(addr) - int(virtual.network_address) < 65535 for addr in addresses):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            # UDP connect 只选择本地路由，不发送应用数据。
            route.connect((str(addresses[0]), 443))
            if route.getsockname()[0] == str(virtual[1]):
                return str(addresses[0])
    raise ValueError("接口未解析到可用的公网地址。")


@log_operation("skills.public_api_get")
async def fetch_public_json(action: SkillNextAction) -> object:
    """接收已审核的目标和查询片段，返回 JSON。非公网地址、非成功状态和超限响应均失败。"""
    endpoint = urlsplit(action.target)
    host = endpoint.hostname
    if (endpoint.scheme != "https" or not host or endpoint.port not in (None, 443)
            or endpoint.username is not None or endpoint.fragment):
        raise ValueError("仅允许公开 HTTPS API。")
    # 地址可携带固定查询串，用户条件由已核验的参数提供。相同键值仅发送一次。
    parts = [endpoint.query, *(part.removeprefix("?") for part in action.arguments)]
    query = "&".join(part for part in parts if part)
    params = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=128)
    params = list(dict.fromkeys(params))
    async with asyncio.timeout(25):
        # 审核后才解析 DNS。固定连接已检查的公网 IP，同时保留原始 Host 和 TLS 证书校验域名。
        address = await _resolve_api_host(host)
        url = httpx.URL(action.target).copy_with(host=address, query=None)
        # 每次调用隔离 Cookie，禁用系统代理与压缩，限制响应体为 512 KiB。
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            async with client.stream("GET", url, params=params, extensions={"sni_hostname": host},
                                     headers={"Host": endpoint.netloc, "Accept": "application/json",
                                              "Accept-Encoding": "identity"}) as response:
                # 只记录状态码，区分服务端拒绝、限流与授权问题。
                logger.info("event=skill_api_response status_code=%d", response.status_code)
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_raw():
                    body.extend(chunk)
                    if len(body) > 524288:
                        raise ValueError("接口响应过大。")
                return json.loads(body)
