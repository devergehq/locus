#!/bin/sh
# Unit tests for skills/evidence-run: evidence_lint.py, render.py and rerun.py.
#
# Everything runs against examples/synthetic.evidence.json and copies of it broken one way
# each, so a case that passes is a rule that holds on a real two-run document, not on a toy.
# No browser, no network: the harness is exercised by the example having been made with it.
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
sk="$root/skills/evidence-run"
example="$sk/examples/synthetic.evidence.json"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

pass=0
fail=0
ok () {
  # Exactly three arguments, or the call itself is broken: a word-split or brace-expanded
  # substitution shifts them, and "$2" = "$3" can then hold by accident.
  if [ $# -ne 3 ]; then
    fail=$((fail + 1)); printf '  FAIL  %-60s called with %s arguments, not 3\n' "$1" "$#"; return
  fi
  if [ "$2" = "$3" ]; then
    pass=$((pass + 1)); printf '  ok    %-60s %s\n' "$1" "$2"
  else
    fail=$((fail + 1)); printf '  FAIL  %-60s expected %s, got %s\n' "$1" "$3" "$2"
  fi
}
# lint FILE [args] -> exit code; output in $work/out
lint () { set +e; python3 "$sk/evidence_lint.py" "$@" >"$work/out" 2>&1; c=$?; set -e; echo "$c"; }
says () { grep -q -- "$1" "$work/out" && echo yes || echo no; }
# broken NAME PYTHON -> a copy of the example with PYTHON applied to `d`
broken () {
  python3 - "$example" "$work/$1.json" "$2" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
exec(sys.argv[3])
json.dump(d, open(sys.argv[2], "w"))
EOF
  echo "$work/$1.json"
}

echo "The example"
ok "lints clean without its files"                 "$(lint "$example" --no-files)" 0
ok "is two runs, the second surgical"              "$(python3 -c "import json;d=json.load(open('$example'));print([r['scope'] for r in d['runs']])")" "['full', 'surgical']"
ok "with stable evidence ids across runs"          "$(python3 -c "import json;d=json.load(open('$example'));print(len({e['id'] for e in d['evidence']})==len(d['evidence']))")" True
ok "fails with files checked, since none ship"     "$(lint "$example")" 1
ok "and says the file is not on disk"              "$(says 'is not on disk')" yes

echo "References"
f=$(broken dangling 'd["matrix"][0]["evidence"].append("E-999")')
ok "a matrix row citing a missing E-id fails"      "$(lint "$f" --no-files)" 1
ok "and names it"                                  "$(says 'M-1 cites E-999')" yes
f=$(broken badreq 'd["matrix"][0]["original"].append("NOPE-1")')
ok "a row citing a missing requirement fails"      "$(lint "$f" --no-files)" 1
f=$(broken finding 'd["findings"][0]["matrix"].append("M-99")')
ok "a finding citing a missing row fails"          "$(lint "$f" --no-files)" 1
f=$(broken dup 'd["evidence"][1]["id"] = d["evidence"][0]["id"]')
ok "an evidence id used twice fails"               "$(lint "$f" --no-files)" 1
f=$(broken flow 'd["evidence"][0]["flow"] = "f9-nowhere"')
ok "evidence in an unknown flow fails"             "$(lint "$f" --no-files)" 1

echo "Traceability and honesty"
f=$(broken untraced 'd["requirements"].append({"id":"CHK-99","layer":"original","source":{"kind":"spec"},"text":"x"})')
ok "a requirement no row or note reaches fails"    "$(lint "$f" --no-files)" 1
ok "and says it reaches nothing"                   "$(says 'CHK-99 (original) reaches no matrix row')" yes
f=$(broken dropped 'd["requirements"].append({"id":"CHK-99","layer":"original","source":{"kind":"spec"},"text":"x"}); d["trace_notes"].append({"kind":"dropped","requirements":["CHK-99"],"text":"dropped"})')
ok "unless a dropped note says why"                "$(lint "$f" --no-files)" 0
f=$(broken bare 'd["matrix"][0]["evidence"] = []')
ok "a met row with no evidence fails"              "$(lint "$f" --no-files)" 1
f=$(broken stub 'd["run"]["env"]["stubs"] = []')
ok "stubbed evidence with no declared stub fails"  "$(lint "$f" --no-files)" 1
f=$(broken auth 'del d["run"]["env"]["auth"]')
ok "a run that does not say how it signed in fails" "$(lint "$f" --no-files)" 1
f=$(broken notrun 'del d["plan"]["not_run"]')
ok "a plan with no not_run list fails"             "$(lint "$f" --no-files)" 1

echo "The verdict"
f=$(broken ready 'd["verdict"]["decision"] = "ready"; d["runs"][-1]["verdict"] = "ready"')
ok "ready with a partial row passes"               "$(lint "$f" --no-files)" 0
f=$(broken blocker 'd["findings"][1]["severity"] = "blocker"')
ok "ready_with_fixes with an open blocker fails"   "$(lint "$f" --no-files)" 1
f=$(broken unmet 'd["verdict"]["decision"] = "ready"; d["runs"][-1]["verdict"] = "ready"; d["matrix"][7]["status"] = "not_met"; d["matrix"][7]["history"][-1]["status"] = "not_met"')
ok "ready with a row not met fails"                "$(lint "$f" --no-files)" 1
f=$(broken disagree 'd["runs"][-1]["verdict"] = "blocked"')
ok "a run whose verdict disagrees fails"           "$(lint "$f" --no-files)" 1

echo "History"
f=$(broken hist 'd["matrix"][0]["history"][-1]["status"] = "partial"')
ok "history ending off the row's status fails"     "$(lint "$f" --no-files)" 1
f=$(broken gap 'd["runs"][1]["n"] = 3')
ok "runs numbered with a gap fail"                 "$(lint "$f" --no-files)" 1
f=$(broken surgical1 'd["runs"][0]["scope"] = "surgical"')
ok "a surgical first run fails"                    "$(lint "$f" --no-files)" 1

echo "Secrets"
f=$(broken bearer 'd["evidence"][23]["http"]["request"]["headers"]["authorization"] = "Bearer abcdefghijklmnop123456"')
ok "an unredacted Authorization header fails"      "$(lint "$f" --no-files)" 1
ok "and says SECRET"                               "$(says 'SECRET: unredacted authorization header')" yes
f=$(broken inlog 'd["evidence"][31]["log"]["lines"].append("curl -H \"Authorization: Bearer abcdefghijklmnop123456\" ...")')
ok "a bearer token inside a log line fails"        "$(lint "$f" --no-files)" 1
f=$(broken jwt 'd["evidence"][31]["log"]["lines"].append("token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnopqrstuv")')
ok "a JWT fails"                                   "$(lint "$f" --no-files)" 1
f=$(broken pw 'd["evidence"][23]["http"]["request"]["body"] = {"email":"a@b.test","password":"hunter2"}')
ok "a password field in a body fails"              "$(lint "$f" --no-files)" 1
ok "--redact rewrites it and then passes"          "$(lint "$f" --no-files --redact)" 0
ok "leaving no password in the file"               "$(grep -c hunter2 "$f" || true)" 0
ok "but keeping the field, redacted"               "$(grep -c '"password": "\[REDACTED\]"' "$f")" 1
f=$(broken safe 'd["evidence"][23]["http"]["request"]["body"] = {"token_type":"Bearer","password_policy":"strong"}')
ok "token_type and password_policy are not secrets" "$(lint "$f" --no-files)" 0

echo "Render"
ev="$work/ev"; mkdir -p "$ev"
cp "$example" "$ev/evidence.json"
python3 - "$ev" <<'EOF'
import json, sys, pathlib, base64
ev = pathlib.Path(sys.argv[1]); d = json.load(open(ev / "evidence.json"))
png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
for e in d["evidence"]:
    for k in ("file", "thumb"):
        if e.get(k):
            p = ev / e[k]; p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(png)
d["evidence"][0]["caption"] = "a caption that tries </script><script>alert(1)</script> to escape"
json.dump(d, open(ev / "evidence.json", "w"))
EOF
set +e; python3 "$sk/render.py" page "$ev" >"$work/out" 2>&1; c=$?; set -e
ok "renders the example with its files present"    "$c" 0
ok "writes site/index.html"                        "$([ -f "$ev/site/index.html" ] && echo yes || echo no)" yes
ok "fills both template slots"                     "$(grep -c '__EVIDENCE_JSON__\|__EVIDENCE_TITLE__' "$ev/site/index.html" || true)" 0
ok "titles it by the ticket"                       "$(grep -c '<title>DEMO-42 evidence run</title>' "$ev/site/index.html")" 1
ok "escapes </script> inside the data"             "$(grep -c '</script><script>alert' "$ev/site/index.html" || true)" 0
ok "writes evidence.json beside the page"          "$([ -f "$ev/site/evidence.json" ] && echo yes || echo no)" yes
ok "lists every cited file in publish.json"        "$(python3 -c "
import json,os;m=json.load(open('$ev/site/publish.json'));d=json.load(open('$ev/site/evidence.json'))
want=set(['index.html','evidence.json']+[e[k] for e in d['evidence'] for k in ('file','thumb') if e.get(k)])
print(all(os.path.exists(f['path']) for f in m['files']) and set(f['as'] for f in m['files'])==want)")" True
python3 - "$ev" <<'EOF'
import json, sys
p = sys.argv[1] + "/evidence.json"; d = json.load(open(p))
d["evidence"][23]["http"]["request"]["headers"]["authorization"] = "Bearer abcdefghijklmnop123456"
json.dump(d, open(p, "w"))
EOF
set +e; python3 "$sk/render.py" page "$ev" --force >"$work/out" 2>&1; c=$?; set -e
ok "refuses a secret, even with --force"           "$c" 1
ok "and says a secret is never forced through"     "$(says 'never forced through')" yes

echo "Re-run: plan"
repo="$work/repo"; mkdir -p "$repo/app"; cd "$repo"
git init -q; echo a > app/server.mjs; echo b > app/codes.mjs
git -c user.name=t -c user.email=t@t.test add -A; git -c user.name=t -c user.email=t@t.test commit -qm one
h1=$(git rev-parse --short HEAD)
echo c >> app/codes.mjs; git -c user.name=t -c user.email=t@t.test commit -qam two
cd "$root"
ev2="$work/ev2"; mkdir -p "$ev2/runs/1"
# Run 1 as it stood before the merge, re-pointed at the fixture repo's first commit.
python3 - "$sk/examples/synthetic.run-1.evidence.json" "$ev2" "$h1" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
d["run"]["head_sha"] = d["runs"][0]["head_sha"] = sys.argv[3]
json.dump(d, open(sys.argv[2] + "/evidence.json", "w"))
EOF
ok "run 1 lints"                       "$(lint "$ev2/evidence.json" --no-files)" 0
set +e; python3 "$sk/rerun.py" plan "$ev2" --repo-dir "$repo" --json >"$work/plan.json" 2>"$work/out"; c=$?; set -e
ok "plan runs against the fixture repo"            "$c" 0
plan () { python3 -c "import json;p=json.load(open('$work/plan.json'));print($1)"; }
ok "sees the one changed file"                     "$(plan "p['changed_files']")" "['app/codes.mjs']"
ok "re-runs the open rows and the touched flow's"  "$(plan "p['rerun']['matrix']")" "['M-3', 'M-4', 'M-7', 'M-8', 'M-9']"
ok "re-runs only the touched and the open flows"   "$(plan "p['rerun']['flows']")" "['f2-refusals', 'f3-loyalty-stub']"
ok "carries the settled, untouched rows"           "$(plan "p['carry']")" "['M-1', 'M-2', 'M-5', 'M-6']"
ok "continues evidence ids after run 1"            "$(plan "p['next_evidence_id']")" 33
ok "writes runs/2/plan.json"                       "$([ -f "$ev2/runs/2/plan.json" ] && echo yes || echo no)" yes
ok "and .next-evidence-id for the harness"         "$(cat "$ev2/.next-evidence-id")" 33

echo "Re-run: merge"
python3 - "$example" "$ev2" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
rr = {"schema": "evidence-run/v1", "run": d["run"], "runs": [{"n": 2, "reason": "fix"}],
      "flows": [f for f in d["flows"] if f["id"] in ("f2-refusals", "f3-loyalty-stub")],
      "evidence": [e for e in d["evidence"] if e["run"] == 2],
      "matrix": [{**r, "history": [r["history"][-1]]} for r in d["matrix"] if r["id"] in ("M-3", "M-4", "M-7", "M-8", "M-9")],
      "findings": d["findings"], "success": d["success"], "plan": d["plan"], "verdict": d["verdict"]}
json.dump(rr, open(sys.argv[2] + "/runs/2/rerun.json", "w"))
EOF
set +e; python3 "$sk/rerun.py" merge "$ev2" >"$work/out" 2>&1; c=$?; set -e
ok "merge folds run 2 in"                          "$c" 0
ok "the merged document lints"                     "$(lint "$ev2/evidence.json" --no-files)" 0
merged () { python3 -c "import json;d=json.load(open('$ev2/evidence.json'));print($1)"; }
ok "with two runs, the second surgical"            "$(merged "[r['scope'] for r in d['runs']]")" "['full', 'surgical']"
ok "M-7 moved not_met → met"                       "$(merged "[h['status'] for h in d['matrix'][6]['history']]")" "['not_met', 'met']"
ok "M-1 was carried, not re-run"                   "$(merged "d['matrix'][0]['history'][-1].get('carried')")" True
ok "no evidence lost: 32 + 16"                     "$(merged "len(d['evidence'])")" 48
ok "run 1 snapshotted under runs/1"                "$(python3 -c "import json;print(len(json.load(open('$ev2/runs/1/evidence.json'))['runs']))")" 1
python3 - "$ev2" <<'EOF'
import json, sys
p = sys.argv[1] + "/runs/3/rerun.json"; import os; os.makedirs(os.path.dirname(p), exist_ok=True)
d = json.load(open(sys.argv[1] + "/evidence.json"))
json.dump({"run": d["run"], "runs": [{"n": 3}], "evidence": [d["evidence"][0]], "matrix": [], "verdict": d["verdict"]}, open(p, "w"))
json.dump({"rerun": {"matrix": ["M-8"]}}, open(sys.argv[1] + "/runs/3/plan.json", "w"))
EOF
set +e; python3 "$sk/rerun.py" merge "$ev2" >"$work/out" 2>&1; c=$?; set -e
ok "a re-run reusing an old evidence id is refused" "$c" 1
ok "and so is one that skips a planned row"        "$(says 'the plan re-runs M-8')" yes

echo "The schema"
ok "parses as JSON"                                "$(python3 -c "import json;json.load(open('$sk/schema/evidence-run.v1.schema.json'));print('yes')")" yes
ok "names every top-level field the linter needs"  "$(python3 -c "
import json,sys;sys.path.insert(0,'$sk');import evidence_lint as l
s=json.load(open('$sk/schema/evidence-run.v1.schema.json'));print(set(l.REQUIRED_TOP)<=set(s['required']))")" True
ok "agrees with the linter on statuses"            "$(python3 -c "
import json,sys;sys.path.insert(0,'$sk');import evidence_common as c
s=json.load(open('$sk/schema/evidence-run.v1.schema.json'));print(tuple(s['\$defs']['status']['enum'])==c.STATUSES)")" True
ok "and on evidence kinds"                         "$(python3 -c "
import json,sys;sys.path.insert(0,'$sk');import evidence_common as c
s=json.load(open('$sk/schema/evidence-run.v1.schema.json'));print(tuple(s['\$defs']['evidence']['properties']['kind']['enum'])==c.EVIDENCE_KINDS)")" True
# Full JSON Schema validation needs ajv, which this repo does not vendor. Point EVIDENCE_AJV at
# a directory holding node_modules/ajv and node_modules/ajv-formats to run it:
#   (cd /tmp/ajv && npm i ajv@8 ajv-formats@3) && EVIDENCE_AJV=/tmp/ajv sh scripts/test-evidence-run.sh
if [ -n "${EVIDENCE_AJV:-}" ]; then
  # In a file, not inline: bash 3.2 brace-expands `{a,b}` inside "$( … )", which once turned a
  # failing node script into an `ok` with its arguments shifted.
  cat > "$work/ajv.js" <<'EOF'
const Ajv = require('ajv/dist/2020'), fmt = require('ajv-formats'), fs = require('fs');
const a = new Ajv({ allErrors: true, strict: false }); fmt(a);
const v = a.compile(JSON.parse(fs.readFileSync(process.argv[2])));
console.log(v(JSON.parse(fs.readFileSync(process.argv[3]))) ? 'yes' : JSON.stringify(v.errors.slice(0, 3)));
EOF
  for ex in synthetic.evidence.json synthetic.run-1.evidence.json; do
    ok "$ex validates against the schema (ajv)" \
      "$(NODE_PATH="$EVIDENCE_AJV/node_modules" node "$work/ajv.js" "$sk/schema/evidence-run.v1.schema.json" "$sk/examples/$ex" 2>&1)" yes
  done
fi

printf '\n%s passed, %s failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
