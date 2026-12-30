import hashlib
import os
from fastapi import HTTPException
import redis.asyncio as aioredis


def positive_policy(name, default):
    value = os.getenv(name, str(default))
    if not value.isascii() or not value.isdigit() or int(value) < 1:
        raise ValueError(f'{name} must be a positive integer')
    return int(value)


_WINDOWS = """
local wait = 0
for i, key in ipairs(KEYS) do
    local count = redis.call('INCR', key)
    local ttl = redis.call('PTTL', key)
    if ttl < 0 then
        redis.call('PEXPIRE', key, 60000)
        ttl = 60000
    end
    if count > tonumber(ARGV[i]) then wait = math.max(wait, math.max(1, ttl)) end
end
return wait
"""


async def _check(redis, keys, limits):
    remaining = await redis.eval(_WINDOWS, len(keys), *keys, *limits)
    if remaining > 0:
        raise HTTPException(429, 'Rate limit exceeded', headers={'Retry-After': str(max(1, (remaining + 999) // 1000))})


async def check_rate_limit(key_id: str, limit_per_min: int, redis: aioredis.Redis, user_id=None) -> None:
    keys, limits = [f'rl:{key_id}'], [limit_per_min]
    if user_id is not None:
        keys.append(f'rl:user:{user_id}')
        limits.append(positive_policy('USER_INFER_RPM', 1000))
    await _check(redis, keys, limits)


async def check_auth_limit(redis, operation, peer):
    name, default = {'register': ('REGISTER_RPM', 10), 'login': ('LOGIN_RPM', 30)}[operation]
    scope = hashlib.sha256(peer.encode()).hexdigest()
    await _check(redis, [f'rl:auth:{operation}:{scope}'], [positive_policy(name, default)])
