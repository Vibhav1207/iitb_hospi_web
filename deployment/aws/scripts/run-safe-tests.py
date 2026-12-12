"""Run suites in separate processes, with integrations disabled and sockets blocked."""
import os
from pathlib import Path
import subprocess
import sys

root = Path(__file__).resolve().parents[3]
patterns = ["test_aws_preparation.py", "test_allocation_emails.py", "test_allocation_whatsapp.py",
            "test_bulk_allot.py", "test_registrations_csv.py",
            "test_disaster_recovery.py", "test_real_integration.py", "test_hospitality_suite.py"]
baseline = "--baseline" in sys.argv
if baseline:
    patterns = ["test_hospitality_suite.py"]
env = {k: v for k, v in os.environ.items() if k.upper() in
       ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")}
env.update(DISASTER_RECOVERY_ENABLED="0", BULK_ALLOT_ENABLED="false", EMAIL_ENABLED="false",
           WHATSAPP_ENABLED="false", LOAD_TEST_MODE="false", SECRET_KEY="isolated-test-only-key",
           DESK_PASSWORD="isolated-password", HOSPITALITY_DEPLOYMENT="test")
failed = False
for pattern in patterns:
    code = '''import socket,sys,unittest,ssl,json,io
def denied(*a,**k): raise AssertionError("Network forbidden in isolated tests")
socket.socket.connect=denied
socket.socket.connect_ex=denied
'''
    if pattern == "test_hospitality_suite.py":
        code += 'sys.modules["psycopg_pool"]=None\n'
    code += f'suite=unittest.defaultTestLoader.discover("tests",pattern={pattern!r})\n'
    if baseline:
        # Read committed sources into already-loaded module objects in memory.
        # No checkout/reset and no modification of the working tree.
        code += '''import subprocess
for name in ("sheets_sync", "bulk_allot", "app"):
    source=subprocess.check_output(["git","show","HEAD:"+name+".py"],text=True)
    exec(compile(source,name+".py","exec"),sys.modules[name].__dict__)
'''
    code += f'''result=unittest.TextTestRunner(stream=io.StringIO()).run(suite)
print(json.dumps(dict(suite={pattern!r},run=result.testsRun,failures=len(result.failures),errors=len(result.errors),skipped=len(result.skipped),problems=[str(t) for t,e in result.failures+result.errors])))
sys.exit(not result.wasSuccessful())'''
    print("RUN", pattern, flush=True)
    result = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True)
    print(result.stdout.strip(), flush=True)
    if not result.stdout.strip():
        print("Suite process failed before producing results; exit", result.returncode, flush=True)
    failed |= result.returncode != 0
sys.exit(failed)
