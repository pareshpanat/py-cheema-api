# Events across workers

New in 1.1.0. Once an app runs on more than one worker, a few things need to reach the other workers or outlive a restart: a chat message for every WebSocket client, a job that must not be lost, an order event for another service. This page covers the pieces py-cheema-api gives you for that. All of them work with no extra installs in a single process; the drivers for Redis, Postgres and the message brokers are optional extras.

| You want to | Use | Reaches |
|---|---|---|
| Run code in this process when something happens | `app.on()` / `app.emit()` | this worker |
| Send a message to every worker's subscribers | `Broadcast` | every worker on the same Redis or Postgres |
| Run work later, with retries, that survives a restart | `JobQueue` with a SQLite or Redis store | whichever worker claims it |
| Talk to other services through a broker | `RabbitMQBroker`, `SQSBroker`, `SNSBroker`, `AzureServiceBusBroker` | anything on the broker |
| Use a standard event format | `CloudEvent` | any CloudEvents consumer |

## App events

```python
from cheema import Cheema, Event

app = Cheema()


@app.on("user.created")
async def send_welcome(data):
    ...


@app.on("user.*")                     # wildcards work
def audit(event: Event):              # ask for the Event to get its name, id and time
    print(event.name, event.id, event.data)


@app.post("/users")
async def create_user():
    await app.emit("user.created", {"id": 1})   # runs listeners in the background
    return {"id": 1}
```

- `await app.emit(name, data)` starts the listeners in the background and returns at once. `wait=True` waits for them.
- A listener can take the data, the `Event`, or nothing.
- A listener that raises is logged as `event.listener_failed`; the others still run.
- At shutdown, listeners still running get `shutdown_drain_timeout` to finish.
- `app.events.info()` gives listener counts and the emitted, failed and dropped totals. More than 10,000 listeners waiting at once (`EventBus(max_pending=...)`) are dropped and logged as `event.dropped`.

App events stay in the worker that emitted them. To reach every worker, publish to a `Broadcast`.

## Broadcast

`Broadcast` is pub/sub on named channels.

```python
from cheema import Broadcast, Cheema, EventSourceResponse

app = Cheema()
broadcast = app.add_broadcast(Broadcast("redis://localhost:6379/0"))


@app.post("/chat")
async def post_chat(text: str):
    await broadcast.publish("chat", {"text": text})   # str is sent as is, anything else as JSON
    return {"ok": True}


@app.get("/chat/stream")
async def chat_stream():
    return EventSourceResponse(broadcast.sse("chat", json_data=True))
```

| Backend | URL | Install |
|---|---|---|
| `MemoryBroadcast` | `Broadcast()` or `"memory://"` | nothing; one process only |
| `RedisBroadcast` | `"redis://..."`, `"rediss://..."`, `"unix://..."` | `[redis]` |
| `PostgresBroadcast` | `"postgresql://..."` | `[postgres]`; messages under 8,000 bytes; channel names over 63 bytes are sent as a hash |

`RedisBroadcast(database=redis_db)` reuses a `RedisDatabase` you added with `app.add_database()` (add the database first). `PostgresBroadcast` opens one dedicated connection for LISTEN. If that connection is lost it connects again by itself and listens to the same channels. Messages published in the meantime don't arrive, and `publish()` raises `ConnectionError` if the connection isn't back within 2 seconds.

Reading a channel:

```python
async with broadcast.subscribe("chat") as sub:
    async for message in sub:
        print(message.channel, message.data, message.json())
```

Each subscriber keeps up to `max_queue` messages (default 1,000). When a slow client falls behind, the oldest messages are dropped and counted in `sub.dropped`.

For WebSockets, `broadcast.relay("chat", manager, group="room-1")` forwards a channel to a `ConnectionManager`'s clients, so publish with `broadcast.publish()` instead of `manager.broadcast_text()` and clients on every worker get the message.

## Durable jobs

`InMemoryJobQueue` loses its jobs when the process stops. `JobQueue` keeps them in a store, so a job survives a restart and any worker can run it.

```python
from cheema import Cheema, JobQueue, RetryPolicy, SQLiteJobStore

app = Cheema()
jobs = app.add_job_queue(JobQueue(SQLiteJobStore("jobs.db"), name="mail", workers=2))


@jobs.job("send_email")
async def send_email(payload, job):
    ...                                   # ask for payload, job and queue by name


@app.post("/signup")
async def signup(email: str):
    await jobs.enqueue("send_email", {"to": email}, retry=RetryPolicy(max_retries=3), idempotency_key=f"welcome:{email}")
    return {"ok": True}
```

| Store | Install | Good for |
|---|---|---|
| `MemoryJobStore` (default) | nothing | tests and one process |
| `SQLiteJobStore("jobs.db")` | nothing | one machine, several workers |
| `RedisJobStore(url)` or `RedisJobStore(database=redis_db)` | `[redis]` | several machines |

How it behaves:

- **Leases.** A worker claims a job for `lease_seconds` (default 60) and extends the lease while the job runs. If the worker dies, another worker claims the job once the lease runs out. That counts as an attempt, so give such jobs `max_retries` of at least 1. With the default `RetryPolicy` the job goes to the failed list instead, where you can replay it. The same holds for a job that `stop_timeout` cuts off at a deploy.
- **Shared stores.** Workers only take jobs they have a handler for, so several queues can share a store. A job whose name no worker knows waits, with a `job.no_handler` warning in the log, and goes to the failed list after 7 days.
- **Retries.** A job that raises runs again after `RetryPolicy`'s delay, up to `max_retries` more times.
- **Dead letters.** A job that still fails is marked `failed` and logged as `job.failed` with `dead_letter=True`. `await jobs.failed_jobs()` lists them and `await jobs.replay(job_id)` queues one again.
- **Idempotency.** A second `enqueue` with the same `idempotency_key` returns the first job's ID.
- **Cleanup.** Succeeded jobs are removed after `keep_succeeded` seconds (default one day). `cheema worker --burst` removes them at its end.
- `await jobs.get_job(id)`, `await jobs.jobs("queued")`, `await jobs.counts()` and `await jobs.stats()` show what's there; `app.add_status_route()` includes the stats.

`RedisJobStore` also picks up jobs that `RedisQueueAdapter` pushed to its list, so code that already enqueues through the adapter keeps working. On Redis Cluster put the prefix in braces, `RedisJobStore(client=cluster, prefix="{jobs}")`, so that each change of a job is one step.

### Run workers in their own process

`app.add_job_queue(queue, workers=False)` runs no workers in the API process. Then run them with the CLI:

```bash
cheema worker main:app                     # every queue and broker; Ctrl+C or SIGTERM stops it cleanly
cheema worker main:app --queue mail --concurrency 4
cheema worker main:app --burst             # run what's due now, then exit (for cron)
```

The worker starts the app as the server would (databases, startup handlers), so jobs can use the same resources.

## Message brokers

Each broker has the same small API: `@broker.subscriber(source)` to handle messages and `await broker.publish(target, message)` to send one. Add it with `app.add_broker(broker)` so it connects at startup and its subscribers run once the app has started.

```python
from cheema import BrokerMessage, Cheema, RabbitMQBroker

app = Cheema()
broker = app.add_broker(RabbitMQBroker("amqp://guest:guest@localhost/"))


@broker.subscriber("orders", concurrency=4)
async def handle_order(data):                       # the decoded body: JSON, text or bytes
    ...


@broker.subscriber("audit", exchange="events", routing_key=["order.*"])
async def audit(message: BrokerMessage):            # or the whole message
    print(message.headers, message.delivery_count, message.data)


@app.post("/orders")
async def create_order():
    await broker.publish("orders", {"id": 1}, headers={"tenant": "acme"})
    return {"ok": True}
```

| Broker | Install | Targets and sources |
|---|---|---|
| `RabbitMQBroker(url)` | `[rabbitmq]` (aio-pika) | queues; `exchange=` and `routing_key=` for exchanges |
| `SQSBroker(region_name=...)` | `[sqs]` (aioboto3) | queue names or URLs; FIFO needs `message_group_id`; consumers need the `sqs:ReceiveMessage`, `sqs:DeleteMessage`, `sqs:GetQueueAttributes` and `sqs:ChangeMessageVisibility` permissions |
| `SNSBroker(topic_arn_prefix=...)` | `[sns]` (aioboto3) | topic ARNs or names; publish only |
| `AzureServiceBusBroker(connection_string)` | `[servicebus]` (azure-servicebus) | queues; `topic=True` and `subscription=` for topics |

What happens to a message:

- A handler that finishes acknowledges it (ack, delete or complete).
- A handler that raises hands it back: RabbitMQ rejects it to the queue's dead-letter exchange (or requeues it with `requeue=True` on the subscriber), SQS lets it come back after the visibility timeout and then follows the queue's redrive policy, and Service Bus abandons it until the entity's max delivery count moves it to the dead-letter queue. Failures are logged as `broker.handler_failed`.
- Dicts and lists are sent as JSON, text as `text/plain`, bytes as they are, and a `CloudEvent` as `application/cloudevents+json`.
- SNS can't be read from directly: subscribe an SQS queue to the topic and read it with `SQSBroker`, which unwraps the SNS envelope.
- `app.add_broker(broker, consume=False)` only publishes from this process; `cheema worker` runs the subscribers (`--broker NAME` picks some).
- On stop, running handlers get `stop_timeout` seconds (30 by default) to finish and acknowledge.
- RabbitMQ queues are declared when the broker connects, for the subscribers registered by then. A message to a queue that doesn't exist is dropped by RabbitMQ and logged as `broker.unroutable`.
- `broker.info()` (and the status route) shows the published, received, handled and failed counts.

SQS and SNS take the usual AWS credentials and region from the environment, or `session_kwargs=` and `endpoint_url=` (LocalStack, for example). Service Bus also takes `namespace=` with an azure-identity `credential=`.

### TIBCO EMS

There's no TIBCO adapter. TIBCO doesn't provide a Python client for EMS, so the options depend on what your TIBCO setup exposes: MQTT through TIBCO's Mosquitto distribution, or a JMS bridge on the Java side that forwards to one of the brokers above.

### Kafka, NATS and anything else: FastStream

For Kafka, NATS or features beyond this small API, use [FastStream](https://faststream.ag2.ai/) next to Cheema. Start and stop its broker with the app:

```python
from faststream.kafka import KafkaBroker

from cheema import Cheema

app = Cheema()
kafka = KafkaBroker("localhost:9092")


@kafka.subscriber("orders")
async def handle_order(data: dict):
    ...


@app.on_event("startup")
async def start_kafka():
    await kafka.start()


@app.on_event("shutdown")
async def stop_kafka():
    await kafka.stop()


@app.post("/orders")
async def create_order():
    await kafka.publish({"id": 1}, topic="orders")
    return {"ok": True}
```

The same pattern works for FastStream's RabbitMQ, NATS and Redis brokers.

## CloudEvents

`CloudEvent` follows the CloudEvents 1.0 spec, in both HTTP modes.

```python
from cheema import Cheema, CloudEvent, CloudEventResponse, Depends, read_cloud_event

app = Cheema()


@app.post("/events")
async def receive(event: CloudEvent = Depends(read_cloud_event)):    # structured or binary; 400 if it isn't a CloudEvent
    reply = CloudEvent(type="com.example.order.accepted", source="/orders", data={"id": event.data["id"]})
    return CloudEventResponse(reply, mode="binary", status=202)
```

- `CloudEvent(type=..., source=..., data=...)` fills in `id`, `time` and `specversion`. `subject`, `datacontenttype`, `dataschema` and `extensions` are optional.
- `event.to_http(mode="structured" | "binary")` returns headers and body; `CloudEvent.from_http(headers, body)` reads either mode.
- `to_json()`, `from_json()`, `to_dict()` and `from_dict()` handle the JSON form; bytes data goes in `data_base64`.
- Publish one to a broker and it goes out as `application/cloudevents+json`.
