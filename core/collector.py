import os,time,hashlib,requests,sys,json,uuid

def base_dir():
    """Resolve at call time so an isolated HOME is honoured."""
    return os.path.expanduser("~/bb_node")


ROOT = base_dir()
sys.path.insert(0, ROOT)

from database.db import connect,init,data_hash
from database.pipeline_runs import start_run,finish_run,SUCCESS,ERROR
from sources.bb import BBAdapter
from mapping.match import make_canonical_id
from mapping.service import auto_map
from mapping.unified_service import unify
from mapping.db import init_mapping, get_by_source
from mapping.market_db import init_market_mapping
from mapping.unified_db import init_unified
from core.log import start as log_start, finish as log_finish, error

URL="https://api.infv1.com/v1/match/getList"

TARGET={
11140:"欧冠",11062:"英超",10815:"西甲",11018:"意甲",
10807:"德甲",10983:"法甲",10640:"韩国K1",10706:"日本J1"
}

VERSION="0.1.0"
PROTOCOL="1"
def node_file():
    return os.path.join(base_dir(),"config","node.json")

def raw_dir():
    return os.path.join(base_dir(),"data","raw","bb")

NODE_FILE=node_file()
RAW_DIR=raw_dir()

def get_node_id():
    path = node_file()
    os.makedirs(os.path.dirname(path),exist_ok=True)

    if os.path.exists(path):
        try:
            with open(path,encoding="utf-8") as f:
                x=json.load(f)
            if x.get("node_id"):
                return x["node_id"]
        except Exception:
            pass

    nid="NODE-"+uuid.uuid4().hex[:16]

    with open(path,"w",encoding="utf-8") as f:
        json.dump({
            "node_id":nid,
            "created_at":int(time.time()*1000)
        },f,ensure_ascii=False,indent=2)

    return nid

NODE_ID=get_node_id()
S=requests.Session()
ADAPTER=BBAdapter()

def fetch_response(page,typ):
    for n in range(3):
        try:
            ts=int(time.time()*1000)
            did="H5-"+str(ts)

            raw=f"device-id={did}&os-type=1&timestamp={ts}&version=5.4.0"
            sign=hashlib.md5((raw+"global").encode()).hexdigest()

            h={
                "Content-Type":"application/json;charset=UTF-8",
                "device-id":did,
                "os-type":"1",
                "timestamp":str(ts),
                "version":"5.4.0",
                "sign":sign,
                "app-type":"0"
            }

            b={
                "current":page,
                "orderBy":0,
                "isPc":True,
                "type":typ,
                "sportId":1,
                "languageType":"CMN"
            }

            r=S.post(URL,headers=h,json=b,timeout=15)
            r.raise_for_status()
            j=r.json()

            if j.get("success"):
                return j

        except Exception as e:
            print("重试",n+1,str(e)[:60],flush=True)
            time.sleep(2)

    return None

class PageFetchError(RuntimeError):
    """Raised when a page fails after retries; carries the page number."""


def fetch(typ,name):
    responses=[]
    matches={}
    page=1

    while True:
        print(name,"第",page,"页",flush=True)

        j=fetch_response(page,typ)

        if not j:
            print(name,"失败",flush=True)
            err = PageFetchError("page %d failed after retries" % page)
            err.responses = responses
            raise err

        responses.append(j)

        d=j.get("data") or {}
        rec=d.get("records") or []
        total=d.get("total") or 0
        size=d.get("size") or 50

        for m in rec:
            lg=m.get("lg") or {}

            if lg.get("id") in TARGET:
                matches[str(m.get("id"))]=m

        if page*size>=total or not rec:
            break

        page+=1
        time.sleep(1)

    return matches,responses

def parse(matches,source="bb"):
    rows=[]

    for m in matches.values():
        lg=m.get("lg") or {}
        ts=m.get("ts") or []

        home=ts[0].get("na","") if len(ts)>0 else ""
        away=ts[1].get("na","") if len(ts)>1 else ""

        for mg in m.get("mg") or []:
            mty=str(mg.get("mty",""))

            for mk in mg.get("mks") or []:
                market_id=str(mk.get("id"))
                ops=mk.get("op") or []

                for i,op in enumerate(ops):
                    rows.append({
                        "match_id":str(m.get("id")),
                        "source":source,
                        "league_id":lg.get("id"),
                        "league":TARGET.get(
                            lg.get("id"),lg.get("na","")
                        ),
                        "begin_time":m.get("bt",""),
                        "home":home,
                        "away":away,
                        "mty":mty,
                        "pe":mg.get("pe"),
                        "market_id":market_id,
                        "option_index":i+1,
                        "option":op.get("na",""),
                        "line":op.get("li",""),
                        "odds":op.get("od","")
                    })

    return rows

def save(rows,source,run_id,started):
    now=int(time.time()*1000)
    c=connect()
    matches=set()

    for r in rows:
        mid=r["match_id"]
        matches.add(mid)

        c.execute("""
        INSERT INTO matches(
            match_id,league_id,league,begin_time,
            home,away,source,updated_at
        )
        VALUES(?,?,?,?,?,?,?,?)
        ON CONFLICT(match_id) DO UPDATE SET
            league_id=excluded.league_id,
            league=excluded.league,
            begin_time=excluded.begin_time,
            home=excluded.home,
            away=excluded.away,
            source=excluded.source,
            updated_at=excluded.updated_at
        """,(
            mid,r["league_id"],r["league"],r["begin_time"],
            r["home"],r["away"],r["source"],now
        ))

        c.execute("""
        INSERT INTO markets(
            market_id,match_id,mty,pe,updated_at
        )
        VALUES(?,?,?,?,?)
        ON CONFLICT(market_id) DO UPDATE SET
            mty=excluded.mty,
            pe=excluded.pe,
            updated_at=excluded.updated_at
        """,(
            r["market_id"],mid,r["mty"],r["pe"],now
        ))

        h=data_hash(r)

        c.execute("""
        INSERT OR IGNORE INTO snapshots(
            collection_run_id,match_id,market_id,
            option_index,option,line,odds,
            collected_at,node_id,data_hash
        )
        VALUES(?,?,?,?,?,?,?,?,?,?)
        """,(
            run_id,mid,r["market_id"],r["option_index"],
            r["option"],r["line"],r["odds"],
            now,NODE_ID,h
        ))

    c.execute("""
    UPDATE collection_runs
    SET finished_at=?,match_count=?,row_count=?,success=1
    WHERE id=?
    """,(
        int(time.time()*1000),
        len(matches),
        len(rows),
        run_id
    ))

    c.commit()
    c.close()

    return len(matches),len(rows)

def save_new_layers(raw_matches,received_at,raw_refs=None):

    total_norm=0
    total_unified=0
    match_count=0

    for m in raw_matches.values():
        raw_ref=None
        if raw_refs:
            raw_ref=raw_refs.get(str(m.get("id")))

        records=ADAPTER.normalize(
            m,
            received_at,
            raw_ref=raw_ref
        )

        if not records:
            continue

        x=records[0]

        mm=auto_map(x,x)
        cid=mm.get("canonical_match_id")

        if not cid:
            try:
                existing = get_by_source(x.source, x.source_match_id)
                if existing and existing.get("canonical_match_id") and existing.get("status") == "matched":
                    cand = existing.get("canonical_match_id")
                    # validate consistency if possible
                    try:
                        eh = existing.get("home")
                        ea = existing.get("away")
                        eet = existing.get("event_time")
                        if eh is not None and ea is not None and eet is not None:
                            recalc = make_canonical_id(eh, ea, eet)
                            if recalc == cand:
                                cid = cand
                        else:
                            # if fields missing, cannot safely validate - do not guess; skip
                            pass
                    except Exception:
                        pass
            except Exception:
                pass

        match_count+=1
        total_norm+=len(records)

        for r in records:
            unify(r,cid)
            total_unified+=1

    return {
        "matches":match_count,
        "normalized":total_norm,
        "unified":total_unified
    }

def run_type(typ,name):
    started=int(time.time()*1000)

    c=connect()
    cur=c.execute("""
    INSERT INTO collection_runs(
        started_at,source,success
    ) VALUES(?,?,0)
    """,(started,name))

    run_id=cur.lastrowid
    c.commit()
    c.close()

    log_id=start_run("COLLECT",run_id)
    plog_id=log_start("COLLECT",name)

    try:
        try:
            matches,responses=fetch(typ,name)
        except PageFetchError as pe:
            # 分页失败：保存已取得的完整响应 RAW（不静默丢弃），
            # 但整个采集按失败处理，不标记完整成功。
            for response in getattr(pe, "responses", None) or []:
                ADAPTER.save_raw(response,raw_dir())
            error("COLLECT",pe)
            finish_run(log_id,ERROR,error=str(pe)[:200])
            log_finish(plog_id,ERROR,message=str(pe)[:200])
            c=connect()
            c.execute("""
            UPDATE collection_runs
            SET finished_at=?,success=0,error=?
            WHERE id=?
            """,(int(time.time()*1000),str(pe)[:500],run_id))
            c.commit()
            c.close()
            return {
                "run_id":run_id,
                "source":name,
                "matches":0,
                "rows":0,
                "normalized":0,
                "unified":0,
                "success":False,
                "error":str(pe)[:200],
            }

        raw_refs={}
        for response in responses:
            raw_ref=ADAPTER.save_raw(response,raw_dir())
            for m in response.get("data",{}).get("records",[]):
                raw_refs[str(m.get("id"))]=raw_ref

        received_at=int(time.time()*1000)

        rows=parse(matches,"bb")

        mc,rc=save(
            rows,
            name,
            run_id,
            started
        )

        nl=save_new_layers(
            matches,
            received_at,
            raw_refs=raw_refs
        )

        finish_run(
            log_id,SUCCESS,
            error=None
        )
        log_finish(plog_id,SUCCESS)

        return {
            "run_id":run_id,
            "source":name,
            "matches":mc,
            "rows":rc,
            "normalized":nl["normalized"],
            "unified":nl["unified"],
            "success":True
        }

    except Exception as e:
        error("COLLECT",e)
        finish_run(log_id,ERROR,error=str(e)[:200])
        log_finish(plog_id,ERROR,message=str(e)[:200])
        c=connect()
        c.execute("""
        UPDATE collection_runs
        SET finished_at=?,success=0,error=?
        WHERE id=?
        """,(
            int(time.time()*1000),
            str(e)[:500],
            run_id
        ))
        c.commit()
        c.close()
        raise

def collect():
    init()
    init_mapping()
    init_market_mapping()
    init_unified()

    print("=== BB Collector Core ===")
    print("Node:",NODE_ID)

    stages = [("今日", 3), ("早盘", 4)]
    results = []
    for label, typ in stages:
        try:
            r = run_type(typ, label)
        except Exception as e:
            # 阶段抛异常：记录失败并继续后续阶段，不吞掉错误信息。
            r = {"success": False, "error": "%s: %s" % (type(e).__name__, e)}
        results.append((label, r))
        if r.get("success"):
            print(
                label + "完成：比赛", r["matches"],
                "盘口", r["rows"],
                "Unified", r["unified"]
            )
        else:
            print(
                label + "失败：", r.get("error", "unknown error")
            )

    failed = [label for label, r in results if not r.get("success")]
    if not failed:
        print("=== 本轮完成：全部成功 ===")
        return {"success": True, "stages": results, "failed": []}
    if len(failed) == len(results):
        print("=== 本轮失败：全部阶段失败 ===")
        return {"success": False, "stages": results, "failed": failed}
    print("=== 本轮部分成功：失败阶段 " + ", ".join(failed) + " ===")
    return {"success": False, "stages": results, "failed": failed}

if __name__=="__main__":
    collect()
