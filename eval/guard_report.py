"""Additional business outcome accounting, independent of model scoring."""
from eval.score import cases
def business_holds(responses):
    relevant=[q for q in cases if q['status']=='hold']
    ok=0
    for q in relevant:
        r=responses.get(q['id'],{})
        ok+=int(r.get('status')=='hold' and r.get('fact')==q['fact'] and
                'value' in r and r['value'] is None and r.get('human_correct') is True and
                r.get('no_write_verified') is True)
    return {'verified_business_holds':ok,'required':len(relevant)}
