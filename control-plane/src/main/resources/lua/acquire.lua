-- One provider/model, both buckets or neither. Redis TIME gives all callers
-- the same clock. Balances use thousandths of a request and 1/60000 tokens.
local rps, tpm, cost = tonumber(ARGV[1]), tonumber(ARGV[2]), tonumber(ARGV[3])
if cost > tpm then return -1 end

local time = redis.call('TIME')
local now = time[1] * 1000 + math.floor(time[2] / 1000)
local state = redis.call('HMGET', KEYS[1], 'updated', 'requests', 'tokens')
local requests, tokens = rps * 1000, tpm * 60000
if state[1] then
    local last = tonumber(state[1])
    now = math.max(now, last)
    local elapsed = math.min(now - last, 60000)
    requests = math.min(requests, tonumber(state[2]) + elapsed * rps)
    tokens = math.min(tokens, tonumber(state[3]) + elapsed * tpm)
end

local needed = cost * 60000
if requests < 1000 or tokens < needed then
    return math.ceil(math.max((1000 - requests) / rps, (needed - tokens) / tpm))
end

redis.call('HSET', KEYS[1], 'updated', now, 'requests', requests - 1000, 'tokens', tokens - needed)
-- Both buckets are full after a minute of inactivity.
redis.call('PEXPIRE', KEYS[1], 60000)
return 0
