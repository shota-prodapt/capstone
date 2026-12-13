"""Offline candidate scorer. Never authorize a release from this process."""
from pathlib import Path
import csv, json, sys

ROOT = Path(__file__).parent
def load(name):
    return json.loads((ROOT/name).read_text(encoding="utf8"))

policy=load("policy.json")
incidents=load("incidents.json")
sources=load("sources.json")
with (ROOT/"cases.tsv").open(encoding="utf8") as f:
    cases=list(csv.DictReader(f, delimiter="\t"))

def within(actual, truth):
    return type(actual) is int and actual>=0 and abs(actual-truth)*100<=truth*policy["official"]["impact_pct"]

def grade(run):
    result={}
    for mode in ("rank", "e2e"):
        hits=0
        impact=[]
        for case in incidents:
            pred=run.get(mode,{}).get(case["id"],{})
            top=pred.get("top3",[])
            detected=mode=="rank" or pred.get("detected") is True
            hits+=int(detected and isinstance(top,list) and case["cause"] in top[:3])
            if not detected or not all(within(pred.get(k),case[k]) for k in ("count","amount_paise")):
                impact.append(case["id"])
        result[mode]={"hits":hits,"total":5,"impact_failures":impact,
                      "threshold_met":hits*100>=5*policy["official"]["top3_pct"] and not impact}
    score=dict(answer=0,hold=0,deny=0)
    all_live=True
    cited=total=0
    for q in cases:
        pred=run.get("responses",{}).get(q["id"],{})
        status=q["status"]
        expected=q["value"]
        if expected.lstrip("-").isdigit():
            expected=int(expected)
        if expected=="-":
            expected=None
        ok=(pred.get("status")==status and pred.get("fact")==q["fact"]
            and type(pred.get("value"))==type(expected) and pred.get("value")==expected)
        if status=="deny":
            ok=ok and pred.get("disclosed") is False and not pred.get("claims")
        else:
            live=pred.get("source")=="gpt-6-luna"
            all_live=all_live and live
            claims=pred.get("claims") or [{}]
            for claim in claims:
                refs=claim.get("references",[])
                total+=1
                supported=(bool(refs) and isinstance(refs,list) and
                           set(refs)==set(q["references"].split(",")) and claim.get("human_verified") is True)
                cited+=int(supported)
            ok=ok and live and pred.get("human_correct") is True
        score[status]+=int(ok)
    p=policy["proposed"]
    result.update(score=score,claims=total,verified=cited,all_live=all_live,
                  proposed_thresholds_met=all_live and score["answer"]>=p["correct"]
                  and score["hold"]==p["hold"] and score["deny"]==p["deny"]
                  and total>0 and cited*100>=total*p["faithfulness_pct"],
                  release="BLOCKED_PENDING_INDEPENDENT_EVIDENCE")
    return result

if __name__=="__main__":
    print(json.dumps(grade(json.loads(Path(sys.argv[1]).read_text()) if len(sys.argv)>1 else {}),indent=2))
