import redis.exceptions

# Every redis-py failure meaning the Redis server can't be reached.
REDIS_UNREACHABLE = (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)
