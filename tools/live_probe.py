"""Opt-in training account only. No input files. No raw content in output."""
import json,os,sys,time,math
import httpx
MODEL="gpt-6-luna"
EMB="text-embedding-3-small"
def verify(ok):
    if not ok: raise ValueError("contract")
def run(mode):
    if (os.getenv("P8_TRAINING_AUTHORIZED")!="yes" or not os.getenv("OPENAI_API_KEY")
        or os.getenv("OPENAI_BASE_URL","https://api.openai.com/v1").rstrip("/")!="https://api.openai.com/v1"):
        print("BLOCKED: verify training quota, key and approved endpoint")
        return 2
    start=time.monotonic()
    tokens=0
    with httpx.Client(timeout=12,trust_env=False,follow_redirects=False) as client:
        def call(data):
            nonlocal tokens
            path="embeddings" if mode=="embedding" else "responses"
            r=client.post("https://api.openai.com/v1/"+path,json=data,
               headers={"Authorization":"Bearer "+os.environ["OPENAI_API_KEY"]})
            r.raise_for_status()
            v=r.json()
            verify(v["model"]==data["model"])
            tokens+=v["usage"]["total_tokens"]
            return v
        if mode=="embedding":
            v=call(dict(model=EMB,input=["Sample roaming tariff","Sample voice tariff"]))
            a,b=[item['embedding'] for item in v["data"]]
            verify(len(a)==len(b)>0 and all(math.isfinite(x) for x in a+b))
            result={"model":EMB,"dimensions":len(a),"chroma_roundtrip":"NOT_TESTED"}
        else:
            def obj(props):
                return dict(type="object",properties=props,required=list(props),additionalProperties=False)
            tool=dict(type="function",name="tariff_lookup",description="Read a public sample tariff",
                      strict=True,parameters=obj({"plan":{"type":"string","enum":["DEMO"]}}))
            messages=[dict(role="user",content="Use tariff_lookup for plan DEMO. Return its price in paise and cite its document ID.")]
            req=dict(model=MODEL,store=False,max_output_tokens=512)
            first=call(dict(req,input=messages,tools=[tool],tool_choice="required",parallel_tool_calls=False))
            calls=[x for x in first["output"] if x["type"]=="function_call"]
            verify(len(calls)==1)
            c=calls[0]
            verify(c["name"]=="tariff_lookup" and json.loads(c["arguments"])=={"plan":"DEMO"})
            messages.extend(first["output"])
            messages.append(dict(type="function_call_output",call_id=c["call_id"],output="Sample price INR 17.00. Document D17."))
            fmt=dict(type="json_schema",name="sample",strict=True,schema=obj({"paise":{"type":"integer"},"citation":{"type":"string"}}))
            second=call(dict(req,input=messages,text={"format":fmt}))
            parts=[p["text"] for x in second["output"] if x["type"]=="message" for p in x["content"] if p["type"]=="output_text"]
            verify(len(parts)==1 and json.loads(parts[0])=={"paise":1700,"citation":"D17"})
            result={"model":MODEL,"tool_and_citation":True}
        print(json.dumps(dict(result,tokens=tokens,seconds=round(time.monotonic()-start,3),cost="unknown")))
    return 0
if __name__=="__main__":
    try:
        verify(sys.argv[1:] in (["luna"],["embedding"]))
        sys.exit(run(sys.argv[1]))
    except Exception as e:
        print("FAILED",type(e).__name__,getattr(getattr(e,'response',None),'status_code',None))
        sys.exit(1)
