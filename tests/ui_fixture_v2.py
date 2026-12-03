"""Local browser fixture: no SDK/network operations and no persistence."""
import sys,threading,time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import core,server
from test_platform import session,tti_config,TEMPLATE,BID

def forbidden(*a,**k):raise RuntimeError("UI fixture forbids cloud operations")
core.Cloud.request=forbidden
core.Cloud.templates=lambda self:[TEMPLATE]
core.Cloud.template=lambda self,tid:{"builds":[{"buildID":BID,"status":"ready"}]}
core.Sandbox.create=forbidden
core.Sandbox.kill=forbidden
class Fixture(server.App):
    def session(self,cookie):
        ctx,new=super().session(cookie)
        if new:
            ctx.settings=session().settings
            for status in ("succeeded","running"):
                cfg=tti_config(runs=100,mode="parallel",concurrency=5,rounds=20)
                job=core.Job(ctx,"tti",cfg);job.status=status
                job.started_at=core.now();job.finished_at=core.now() if status=="succeeded" else None
                for i in range(1,26):
                    row=dict.fromkeys(core.CSV_FIELDS,"");row.update(round=i,status="success",sandbox_status="success",sandbox_tti_ms=100+i,create_ms=80+i,app_ready_ms=20,tti_total_ms=100+i,openclaw_ready_ms=20,openclaw_ready_status="success",target_build_valid=True,cleanup_success=True)
                    job.rows.append(row)
                job.completed=25;ctx.jobs[job.id]=job
                if status=="running":
                    def finish(j=job):
                        j.cancel.wait();j.status="cancelled";j.finished_at=core.now()
                    threading.Thread(target=finish,daemon=True).start()
        return ctx,new
app=Fixture();srv=server.make_server(0,app)
print(srv.server_port,flush=True)
try:srv.serve_forever()
finally:srv.server_close();app.executor.shutdown(wait=True)
