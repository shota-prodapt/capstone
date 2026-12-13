"""Phase 8 local probe only. Serve in a new process; never log request contents."""
from fastapi import FastAPI, Header, HTTPException
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import hmac, os
app = FastAPI(openapi_url=None,docs_url=None,redoc_url=None)
exporter = InMemorySpanExporter()
provider = TracerProvider()
provider.add_span_processor(SimpleSpanProcessor(exporter))
tracer = provider.get_tracer("p8")
@app.get("/health")
def health(authorization: str = Header(default="")):
    key=os.getenv("P8_HEALTH_KEY")
    if not key:
        raise HTTPException(503, "NOT_CONFIGURED")
    if not hmac.compare_digest(authorization.encode(), ("Bearer "+key).encode()):
        raise HTTPException(401,"UNAUTHORIZED")
    with tracer.start_as_current_span("health",record_exception=False) as span:
        span.set_attribute("correlation_id","corr-42")
        span.set_attribute("result","ok")
    record=exporter.get_finished_spans()[-1]
    if dict(record.attributes)!={"correlation_id":"corr-42","result":"ok"} or record.events:
        raise HTTPException(503,"TRACE_POLICY")
    exporter.clear()
    return {"status":"ok","correlation_id":"corr-42"}
