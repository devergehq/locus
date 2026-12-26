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

# A full template: plain `mktemp -d` ignores TMPDIR on macOS.
tmp=${TMPDIR:-/tmp}
work=$(mktemp -d "${tmp%/}/locus.XXXXXX")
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
# A met row whose only proof is stubbed: the first met row, pointed at one stubbed item.
stubonly='s=next(e["id"] for e in d["evidence"] if e.get("stubbed")); r=next(r for r in d["matrix"] if r["status"]=="met"); r["evidence"]=[s]'
f=$(broken stubonly "$stubonly; r.pop(\"note\", None)")
ok "a met row proven only by stubbed evidence fails" "$(lint "$f" --no-files)" 1
ok "and says to give the reason or mark it not_met" "$(says 'met on stubbed evidence only')" yes
f=$(broken stubnote "$stubonly; r[\"note\"] = \"The menu logic is the same whatever the rows hold.\"")
ok "unless its note says why"                      "$(lint "$f" --no-files)" 0
f=$(broken origin 'd["run"]["env"]["stubs"][0]["origin"] = "fixture"')
ok "a stub origin other than run or change fails"  "$(lint "$f" --no-files)" 1
f=$(broken stublist 's=next(e for e in d["evidence"] if e.get("stubbed")); s["stub"]=[s["stub"], "S9"]')
ok "an item naming an undeclared stub in a list fails" "$(lint "$f" --no-files)" 1
f=$(broken stublistok 's=next(e for e in d["evidence"] if e.get("stubbed")); s["stub"]=[s["stub"]]')
ok "a list of declared stubs passes"               "$(lint "$f" --no-files)" 0
f=$(broken change 'd["run"]["env"]["stubs"][0]["origin"] = "change"')
ok "a stub the change ships passes"                "$(lint "$f" --no-files)" 0
f=$(broken blockedmet 'r=next(r for r in d["matrix"] if r["status"]=="met"); r["blocked_by"]="BAK-15"')
ok "blocked_by on a met row fails"                 "$(lint "$f" --no-files)" 1

echo "The verdict"
f=$(broken ready 'd["verdict"]["decision"] = "ready"; d["runs"][-1]["verdict"] = "ready"')
ok "ready with a partial row passes"               "$(lint "$f" --no-files)" 0
f=$(broken blocker 'd["findings"][1]["severity"] = "blocker"')
ok "ready_with_fixes with an open blocker fails"   "$(lint "$f" --no-files)" 1
f=$(broken unmet 'd["verdict"]["decision"] = "ready"; d["runs"][-1]["verdict"] = "ready"; d["matrix"][7]["status"] = "not_met"; d["matrix"][7]["history"][-1]["status"] = "not_met"')
ok "ready with a row not met fails"                "$(lint "$f" --no-files)" 1
# A row no open finding cites, set to not met: the change owns it, so ready_with_fixes is wrong.
owned='cited={m for f in d["findings"] if f.get("status","open")=="open" for m in f.get("matrix") or []}; r=next(r for r in d["matrix"] if r["id"] not in cited); r["status"]="not_met"; r["history"][-1]["status"]="not_met"; r.pop("evidence_note", None)'
f=$(broken owned "$owned")
ok "ready_with_fixes with an owned unmet row fails" "$(lint "$f" --no-files)" 1
ok "and says it is request_changes"                "$(says 'which is request_changes')" yes
f=$(broken blocked "$owned; r[\"blocked_by\"] = \"BAK-15 (R2)\"")
ok "unless the row is blocked_by other work"       "$(lint "$f" --no-files)" 0
f=$(broken blockedready "$owned; r[\"blocked_by\"] = \"BAK-15 (R2)\"; d[\"verdict\"][\"decision\"] = \"ready\"; d[\"runs\"][-1][\"verdict\"] = \"ready\"")
ok "but ready with a blocked_by row still fails"   "$(lint "$f" --no-files)" 1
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
f=$(broken form 'd["evidence"][23]["http"]["request"]["body"] = "email=cc%40example.test&password=Hunter2pass&_token=csrfabc"')
ok "a password in a form body kept as text fails"  "$(lint "$f" --no-files)" 1
ok "and names the form field"                      "$(says "form field 'password'")" yes
ok "and the Laravel _token beside it"              "$(says "form field '_token'")" yes
ok "--redact rewrites the form body and passes"    "$(lint "$f" --no-files --redact)" 0
ok "leaving no password in the file"               "$(grep -c Hunter2pass "$f" || true)" 0
ok "but keeping the login, which is not a secret"  "$(grep -c 'email=cc%40example.test' "$f")" 1
f=$(broken jsonstr 'd["evidence"][23]["http"]["request"]["body"] = "{\"email\":\"a\",\"password\":\"Hunter2pass\"}"')
ok "a password in a JSON body kept as text fails"  "$(lint "$f" --no-files)" 1
f=$(broken oauth 'd["evidence"][23]["http"]["url"] = "https://app.test/auth/callback?code=def50200abc&state=xyz"')
ok "an OAuth code beside its state fails"          "$(lint "$f" --no-files)" 1
f=$(broken discount 'd["evidence"][23]["http"]["url"] = "https://shop.test/cart?code=SAVE10"')
ok "a discount code= is not a secret"              "$(lint "$f" --no-files)" 0
f=$(broken shotkind 'd["evidence"][23]["shot"] = "element"')
ok "a shot on an item that is not a screenshot fails" "$(lint "$f" --no-files)" 1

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
python3 - "$ev" <<'EOF'
import json, sys
p = sys.argv[1] + "/evidence.json"; d = json.load(open(p))
d["evidence"][23]["http"]["request"]["headers"]["authorization"] = "[REDACTED]"
d["evidence"][23]["http"]["request"]["body"] = "email=a%40b.test&password=Hunter2pass"
json.dump(d, open(p, "w"))
EOF
set +e; python3 "$sk/render.py" page "$ev" --force >"$work/out" 2>&1; c=$?; set -e
ok "refuses a password in a form body, even with --force" "$c" 1
ok "the menu sits in the content column"           "$(grep -c '<div class="w navin">' "$sk/template/index.html")" 1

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
python3 "$sk/rerun.py" plan "$ev2" --repo-dir "$repo" >"$work/out" 2>&1 || true
ok "says loudly which run of the directory it is"  "$(says 'THIS IS RUN 2 OF THIS EVIDENCE DIRECTORY')" yes
ok "and that sign-in flows are not a widening"     "$(says 'That is not a widening')" yes
ok "and reminds you of stubs that may differ"      "$(says 'add a run_notes entry')" yes
echo 33 > "$ev2/.next-evidence-id"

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
python3 - "$ev2" <<'EOF'
import json, sys
p = sys.argv[1] + "/runs/3/rerun.json"; d = json.load(open(p))
d["run"] = {"env": {"capture": {"excluded_sign_in": 2}}}
json.dump(d, open(p, "w"))
EOF
set +e; python3 "$sk/rerun.py" merge "$ev2" >"$work/out" 2>&1; c=$?; set -e
ok "a re-run that names no head is refused"        "$c" 1
ok "and says to name the commit it drove"          "$(says 'names no head_sha')" yes

echo "Capture counts and republishing"
ev3="$work/ev3"; mkdir -p "$ev3/runs/1/fragments"
cat > "$ev3/runs/1/fragments/f1-x.json" <<'EOF'
{"flow": {"id": "f1-x", "title": "X", "mode": "api", "run": 1, "touches": []}, "evidence": [{"id": "E-1", "kind": "note", "flow": "f1-x", "step": 1, "run": 1, "caption": "x"}]}
EOF
echo '{"excluded_sign_in": 2, "excluded_hosts": ["portal.test"], "ignored_dev_tools": 120}' > "$ev3/runs/1/capture.json"
python3 "$sk/render.py" assemble "$ev3" >/dev/null 2>&1
ok "assemble puts what the harness left out on the run" "$(python3 -c "import json;d=json.load(open('$ev3/evidence.json'));print(d['run']['env']['capture']['excluded_sign_in'], d['run']['env']['capture']['ignored_dev_tools'])")" "2 120"
ok "publish.json names no page for a new document"  "$(python3 -c "import json;print('artifact_url' in json.load(open('$ev/site/publish.json')))")" False
python3 - "$ev" <<'EOF'
import json, sys
p = sys.argv[1] + "/evidence.json"; d = json.load(open(p))
d["evidence"][23]["http"]["request"]["body"] = {"ok": True}
d["run"]["artifact_url"] = "https://claude.ai/artifact/EXAMPLE"
json.dump(d, open(p, "w"))
EOF
python3 "$sk/render.py" page "$ev" >/dev/null 2>&1 || true
ok "but names the page a document already lives on" "$(python3 -c "import json;print(json.load(open('$ev/site/publish.json')).get('artifact_url'))")" "https://claude.ai/artifact/EXAMPLE"
ok "in replace mode, so stale files are removed"   "$(python3 -c "import json;print(json.load(open('$ev/site/publish.json')).get('mode'))")" replace
n_pub=$(python3 -c "import json;print(len(json.load(open('$ev/site/publish.json'))['files']))")
ok "and says how many files it will publish"       "$(python3 "$sk/render.py" page "$ev" 2>&1 | grep -c "($n_pub files to publish")" 1
ev4="$work/ev4"; mkdir -p "$ev4/runs/1/fragments"
cat > "$ev4/runs/1/fragments/f1-x.json" <<'EOF'
{"flow": {"id": "f1-x", "title": "X", "mode": "ui", "run": 1, "touches": [], "video": "E-2"}, "evidence": [{"id": "E-1", "kind": "note", "flow": "f1-x", "step": 1, "run": 1, "caption": "Flow stopped"}, {"id": "E-2", "kind": "video", "flow": "f1-x", "run": 1, "caption": "Recording of X", "file": "video/f1-x.webm"}]}
EOF
cat > "$ev4/runs/1/fragments/f1-x.a2.json" <<'EOF'
{"flow": {"id": "f1-x", "title": "X", "mode": "ui", "run": 1, "touches": [], "video": "E-4"}, "evidence": [{"id": "E-3", "kind": "note", "flow": "f1-x", "step": 1, "run": 1, "caption": "ok"}, {"id": "E-4", "kind": "video", "flow": "f1-x", "run": 1, "caption": "Recording of X (attempt 2)", "file": "video/f1-x-a2.webm"}]}
EOF
python3 "$sk/render.py" assemble "$ev4" >/dev/null 2>&1
ok "a retried flow keeps both attempts' evidence"  "$(python3 -c "import json;d=json.load(open('$ev4/evidence.json'));print(len(d['evidence']), len(d['flows']))")" "4 1"
ok "and the retry's video is the flow's"           "$(python3 -c "import json;d=json.load(open('$ev4/evidence.json'));print(d['flows'][0]['video'])")" E-4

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
ok "and on stub origins"                           "$(python3 -c "
import json,sys;sys.path.insert(0,'$sk');import evidence_common as c
s=json.load(open('$sk/schema/evidence-run.v1.schema.json'));print(tuple(s['\$defs']['env']['properties']['stubs']['items']['properties']['origin']['enum'])==c.STUB_ORIGINS)")" True
ok "and on screenshot scopes"                      "$(python3 -c "
import json,sys;sys.path.insert(0,'$sk');import evidence_common as c
s=json.load(open('$sk/schema/evidence-run.v1.schema.json'));print(tuple(s['\$defs']['evidence']['properties']['shot']['enum'])==c.SHOT_SCOPES)")" True

echo "The harness (node, no browser)"
if command -v node >/dev/null 2>&1; then
  cat > "$work/harness.mjs" <<'EOF'
const m = await import(process.argv[2]);
const py = process.argv[3];
const out = {
  key_agrees: m.SECRET_KEY.source === py,
  form: m.bodyFor('email=a%40b.test&password=Hunter2pass&_token=csrfabc'),
  json: JSON.stringify(m.bodyFor('{"email":"a","password":"Hunter2pass"}')),
  oauth: m.redactText('https://app.test/auth/callback?code=abc123&state=xyz'),
  discount: m.redactText('https://shop.test/cart?code=SAVE10'),
  location: m.headersFor({ Location: 'https://app.test/cb?code=zz&state=1' }).location,
  login: m.isSignInTraffic('https://portal.test/login', 'email=a&password=b'),
  authorize: m.isSignInTraffic('https://portal.test/oauth/authorize?client_id=1', null),
  pwbody: m.isSignInTraffic('https://app.test/api/profile', '{"password":"x"}'),
  host: m.isSignInTraffic('https://idp.test/api/me', null, ['idp.test']),
  app: m.isSignInTraffic('https://app.test/api/assignments/9', '{"status":"withdrawn"}'),
  policy: JSON.stringify(m.redactValue({ password_policy: 'strong', user_password: 'x' })),
  nextdev: m.isDevToolTraffic('http://app.test/__nextjs_original-stack-frames'),
  boost: m.isDevToolTraffic('https://portal.test/_boost/browser-logs'),
  appget: m.isDevToolTraffic('http://app.test/api/assignments'),
};
for (const [k, v] of Object.entries(out)) console.log(`${k}\t${v}`);
EOF
  pykey=$(python3 -c "import sys;sys.path.insert(0,'$sk');import evidence_common as c;print(c.SECRET_KEY.pattern)")
  node "$work/harness.mjs" "$sk/harness/capture.mjs" "$pykey" >"$work/h" 2>&1 || true
  h () { awk -F'\t' -v k="$1" '$1==k{print $2}' "$work/h"; }
  ok "agrees with the linter on secret field names"  "$(h key_agrees)" true
  ok "redacts a password and _token in a form body"  "$(h form)" 'email=a%40b.test&password=[REDACTED]&_token=[REDACTED]'
  ok "redacts a password in a JSON body"             "$(h json)" '{"email":"a","password":"[REDACTED]"}'
  ok "redacts an OAuth code beside its state"        "$(h oauth)" 'https://app.test/auth/callback?code=[REDACTED]&state=xyz'
  ok "keeps a discount code"                         "$(h discount)" 'https://shop.test/cart?code=SAVE10'
  ok "redacts a code in a Location header"           "$(h location)" 'https://app.test/cb?code=[REDACTED]&state=1'
  ok "does not capture a login POST"                 "$(h login)" true
  ok "nor an OAuth authorize"                        "$(h authorize)" true
  ok "nor any body carrying a password"              "$(h pwbody)" true
  ok "nor a host in excludeHosts"                    "$(h host)" true
  ok "but captures the app's own calls"              "$(h app)" false
  ok "and keeps password_policy"                     "$(h policy)" '{"password_policy":"strong","user_password":"[REDACTED]"}'
  ok "skips Next's dev overlay as noise"             "$(h nextdev)" true
  ok "and Laravel Boost's browser logs"              "$(h boost)" true
  ok "but not the app's own calls"                   "$(h appget)" false
  # Runs, retries and capture.json with API-mode flows: no browser needed.
  cat > "$work/retry.mjs" <<'EOF'
import fs from 'node:fs';
const { openRun } = await import(process.argv[2]);
const out = process.argv[3];
const pass = async (retry) => {
  const run = await openRun({ outDir: out, baseURL: 'http://127.0.0.1:9' });
  const f = await run.flow({ id: 'f1-api', title: 'API', mode: 'api', stubs: ['S1'], retry });
  await f.fail('the service did not answer');
  await f.finish();
  await run.close();
};
await pass(false);
let refused = false;
try { await pass(false); } catch (e) { refused = /retry: true/.test(e.message); }
await pass(true);
const cap = JSON.parse(fs.readFileSync(out + '/runs/1/capture.json', 'utf8'));
const frags = fs.readdirSync(out + '/runs/1/fragments').sort().join(',');
const a2 = JSON.parse(fs.readFileSync(out + '/runs/1/fragments/f1-api.a2.json', 'utf8'));
console.log(`refused\t${refused}`);
console.log(`frags\t${frags}`);
console.log(`passes\t${cap.passes}`);
console.log(`failnote\t${a2.evidence.find((e) => e.kind === 'note').caption}`);
console.log(`attempt\t${[...new Set(a2.evidence.map((e) => e.attempt))].join(',')}`);
EOF
  node "$work/retry.mjs" "$sk/harness/capture.mjs" "$work/ev5" >"$work/h" 2>&1 || true
  ok "a flow driven twice without retry is refused"  "$(h refused)" true
  ok "with retry, the attempt gets its own fragment" "$(h frags)" 'f1-api.a2.json,f1-api.json'
  ok "and capture.json adds both closed passes"       "$(h passes)" 2
  ok "f.fail() records why the flow stopped"         "$(h failnote)" 'Flow stopped (attempt 2)'
  ok "a retry's items say which attempt they are"    "$(h attempt)" 2
else
  echo "  skip  node is not installed"
fi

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

# --- The schema is enforced by the lint, the way Review Desk enforces it -------------------
python3 - "$sk/examples/synthetic.evidence.json" "$work/badgen.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1])); d["run"]["generated_by"] = "evidence-run skill abc123"
json.dump(d, open(sys.argv[2], "w"))
EOF
ok "the lint refuses a document that fails the schema" "$(lint "$work/badgen.json" --no-files)" 1
ok "and names the field"                           "$(grep -c 'schema: \$.run.generated_by' "$work/out")" 1
python3 - "$sk/examples/synthetic.evidence.json" "$work/attempt.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1])); d["evidence"][0]["attempt"] = 1
json.dump(d, open(sys.argv[2], "w"))
EOF
ok "attempt starts at 2: a first attempt has none"  "$(lint "$work/attempt.json" --no-files)" 1

python3 - "$sk/examples/synthetic.evidence.json" "$work/tn.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1])); d["trace_notes"][0]["evidence"] = ["E-999"]
json.dump(d, open(sys.argv[2], "w"))
EOF
ok "a trace note citing missing evidence fails"    "$(lint "$work/tn.json" --no-files)" 1
ev6="$work/ev6"; mkdir -p "$ev6"
python3 - "$ev" "$ev6" <<'EOF'
import json, shutil, sys
src, dst = sys.argv[1], sys.argv[2]
shutil.copytree(src, dst, dirs_exist_ok=True); shutil.rmtree(dst + "/site", ignore_errors=True)
d = json.load(open(dst + "/evidence.json"))
shot = next(e for e in d["evidence"] if e["kind"] == "screenshot")
shot["shot"] = "element"; shot.pop("thumb", None)
open(dst + "/shot-id", "w").write(shot["id"])
json.dump(d, open(dst + "/evidence.json", "w"))
EOF
python3 "$sk/render.py" page "$ev6" >/dev/null 2>&1 || true
ok "a close-up gets no blurry thumbnail"           "$(python3 -c "import json;d=json.load(open('$ev6/site/evidence.json'));i=open('$ev6/shot-id').read();print(bool(next(e for e in d['evidence'] if e['id']==i).get('thumb')))")" False
ok "a home directory becomes ~ in Python"           "$(python3 -c "import sys;sys.path.insert(0,'$sk');import evidence_common as ec;print(ec.strip_home({'t':['at /Users/someone/app/x.php:3 and /home/ci/w']}))")" "{'t': ['at ~/app/x.php:3 and ~/w']}"
ok "and in the harness, secrets still redacted"    "$(cd "$sk/harness" && node -e "import('./capture.mjs').then(m=>console.log(m.redactText('{\"file\":\"/Users/someone/a.php\",\"password\":\"x\"}')))")" '{"file":"~/a.php","password":"[REDACTED]"}'
# --- No browser: the run says so once and carries on -------------------------------------------
nd="$work/nodriver"; mkdir -p "$nd"; cp "$sk/harness/capture.mjs" "$nd/"
cat > "$nd/t.mjs" <<'EOF'
import { openRun } from './capture.mjs';
const run = await openRun({ outDir: 'out', baseURL: 'http://127.0.0.1:9' });
const api = await run.flow({ id: 'f1-api', title: 'API', mode: 'api' }); await api.finish();
let caught = 'none';
try { await run.flow({ id: 'f2-ui', title: 'UI' }); } catch (e) { caught = `${e.name}:${e.noDriver}:${/never globally/.test(e.message)}`; }
await run.close();
console.log(caught);
EOF
ok "a UI flow with no browser throws NoDriver, saying what to do" "$(cd "$nd" && node t.mjs 2>&1 | tail -1)" "NoDriver:true:true"
ok "and the API flow before it was still recorded"  "$([ -f "$nd/out/runs/1/fragments/f1-api.json" ] && echo yes || echo no)" yes
printf '\n%s passed, %s failed\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
