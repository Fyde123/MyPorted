#!/usr/bin/env python3
"""Archive complete Wesker-related YouTube source videos via Invidious byte ranges."""
from __future__ import annotations
import hashlib, json, re, shutil, subprocess, time, urllib.parse, urllib.request
from pathlib import Path
from typing import Any

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130 Safari/537.36"
INSTANCES = (
    "https://yt.chocolatemoo53.com",
    "https://invidious.nerdvpn.de",
    "https://invidious.tiekoetter.com",
)
CHUNK = 8 * 1024 * 1024
RETRIES = 5
SOURCES = [
    {"name":"wesker_melee_dedicated","id":"LO8V2A_jOHw","hint":"wesker","expected":"Resident Evil 5 - Albert Wesker Melee Moves","policy":"dedicated_wesker_reference_candidate"},
    {"name":"wesker_dash_dedicated","id":"5lhVXx06wM4","hint":"wesker","expected":"Resident Evil 5 / Biohazard 5 - Albert Wesker's Dash Attack (Special Moves)","policy":"dedicated_wesker_reference_candidate"},
    {"name":"wesker_mixed_compilation_review_only","id":"7S4Jkuqqr3U","hint":"wesker","expected":"RESIDENT EVIL 5 - Best Villain (Albert Wesker) - Combat Moves","policy":"review_only_mixed_actors_excluded_from_training"},
    {"name":"wesker_solo_all_maps","id":"zl_fONF65lk","hint":"wesker","expected":"Resident Evil 5 - The Mercenaries - All Maps on Solo with Wesker","policy":"solo_wesker_player_candidate_enemies_not_wesker"},
    {"name":"wesker_solo_room_of_doom","id":"U7uzHgWO7xg","hint":"wesker","expected":"The Mercenaries Room of Doom Solo 761k Wesker | Resident Evil 5 PC","policy":"solo_wesker_player_candidate_stage_mod_enemies_not_wesker"},
    {"name":"wesker_all_cutscenes","id":"JUteDaWlhA4","hint":"wesker","expected":"Resident Evil 5- All Albert Wesker CutScenes 1080p 60Fps","policy":"cutscene_review_only_actor_isolation_required"},
]

def req(url: str, headers: dict[str,str] | None = None, timeout: int = 45):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent":UA, **(headers or {})}), timeout=timeout)

def get_metadata(instance: str, source: dict[str,str]) -> dict[str,Any]:
    url=f"{instance}/api/v1/videos/{source['id']}?local=true"
    last=None
    for attempt in range(1,4):
        try:
            with req(url,{"Accept":"application/json"},35) as r:
                data=json.loads(r.read(4_000_000).decode("utf-8","replace"))
            if not isinstance(data,dict) or data.get("videoId")!=source["id"]:
                raise RuntimeError(f"metadata video ID mismatch: {getattr(data,'get',lambda *_:None)('videoId')!r}")
            title=data.get("title")
            if not isinstance(title,str) or source["hint"] not in title.lower():
                raise RuntimeError(f"metadata title mismatch: {title!r}")
            if int(data.get("lengthSeconds") or 0)<=0:
                raise RuntimeError("missing source duration")
            return data
        except Exception as e:
            last=e
            if attempt<3:
                print(f"METADATA_RETRY {source['id']} {attempt}/3 {type(e).__name__}: {e}",flush=True)
                time.sleep(attempt*2)
    raise RuntimeError(f"metadata failed: {type(last).__name__}: {last}")

def fmt_height(x: dict[str,Any]) -> int:
    for value in (x.get("resolution"),x.get("qualityLabel")):
        if isinstance(value,str):
            m=re.search(r"(\d{3,4})p",value) or re.search(r"x(\d{3,4})",value)
            if m: return int(m.group(1))
    return 0

def select_formats(meta: dict[str,Any]):
    videos=[]; audios=[]
    for x in meta.get("adaptiveFormats") or []:
        if not isinstance(x,dict) or x.get("itag") is None: continue
        kind=str(x.get("type") or "").lower()
        if kind.startswith("video/mp4") and fmt_height(x)>0:
            item=dict(x); item["_height"]=fmt_height(x); videos.append(item)
        elif kind.startswith("audio/mp4"):
            audios.append(dict(x))
    if not videos: raise RuntimeError("no adaptive MP4 video format")
    capped=[x for x in videos if x["_height"]<=720]
    video=max(capped or videos,key=lambda x:(x["_height"],int(x.get("fps") or 0),int(x.get("bitrate") or 0)))
    audio=max(audios,key=lambda x:int(x.get("bitrate") or 0)) if audios else None
    return video,audio

def stream_url(instance: str, vid: str, itag: Any) -> str:
    return f"{instance}/latest_version?{urllib.parse.urlencode({'id':vid,'itag':str(itag),'local':'true'})}"

def parse_range(value: str):
    m=re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+)",(value or "").strip())
    if not m: raise RuntimeError(f"invalid Content-Range: {value!r}")
    a,b,c=map(int,m.groups())
    if a<0 or b<a or c<=b: raise RuntimeError(f"inconsistent Content-Range: {value!r}")
    return a,b,c

def probe(instance: str, vid: str, itag: Any):
    url=stream_url(instance,vid,itag)
    with req(url,{"Accept":"video/mp4,*/*;q=0.8","Accept-Encoding":"identity","Range":"bytes=0-65535","Referer":instance+"/","Origin":instance},60) as r:
        if r.status!=206: raise RuntimeError(f"probe HTTP {r.status}, expected 206")
        start,end,total=parse_range(r.headers.get("Content-Range",""))
        body=r.read(65537)
        if start!=0 or len(body)!=end+1 or total<=end: raise RuntimeError(f"invalid probe range or body ({len(body)} bytes)")
        return total,{"http_status":r.status,"content_range":r.headers.get("Content-Range"),"probe_bytes":len(body)}

def download(instance: str, vid: str, itag: Any, total: int, target: Path):
    url=stream_url(instance,vid,itag); part=target.with_suffix(target.suffix+".part")
    part.unlink(missing_ok=True); h=hashlib.sha256(); done=0
    target.parent.mkdir(parents=True,exist_ok=True)
    with part.open("wb") as out:
        while done<total:
            start=done; end=min(total-1,start+CHUNK-1); expected=end-start+1; last=None
            for attempt in range(1,RETRIES+1):
                try:
                    with req(url,{"Accept":"video/mp4,*/*;q=0.8","Accept-Encoding":"identity","Range":f"bytes={start}-{end}","Referer":instance+"/","Origin":instance},180) as r:
                        if r.status!=206: raise RuntimeError(f"HTTP {r.status}, expected 206")
                        got=parse_range(r.headers.get("Content-Range",""))
                        if got!=(start,end,total): raise RuntimeError(f"range mismatch: {got} vs {(start,end,total)}")
                        block=r.read(expected+1)
                        if len(block)!=expected: raise RuntimeError(f"short body {len(block)} vs {expected}")
                        out.write(block); out.flush(); h.update(block); done+=len(block); last=None; break
                except Exception as e:
                    last=e
                    if attempt<RETRIES:
                        print(f"RANGE_RETRY {vid} {start}-{end} {attempt}/{RETRIES}: {type(e).__name__}: {e}",flush=True)
                        time.sleep(min(15,attempt*3))
            if last is not None: raise RuntimeError(f"range {start}-{end} failed: {type(last).__name__}: {last}")
            print(f"RANGE_PROGRESS {vid} {done}/{total} {done*100/total:.1f}%",flush=True)
    if done!=total or part.stat().st_size!=total: raise RuntimeError("downloaded stream size mismatch")
    part.replace(target)
    return {"bytes":total,"sha256":h.hexdigest()}

def probe_media(path: Path):
    p=subprocess.run(["ffprobe","-v","error","-show_entries","format=duration,size:stream=codec_type,codec_name,width,height","-of","json",str(path)],capture_output=True,text=True,timeout=180)
    if p.returncode: raise RuntimeError(f"ffprobe failed: {p.stderr[-1200:]}")
    d=json.loads(p.stdout); f=d.get("format") or {}; duration=float(f.get("duration") or 0)
    if duration<=0: raise RuntimeError("invalid ffprobe duration")
    return {"duration_seconds":duration,"size_bytes":int(f.get("size") or path.stat().st_size),"streams":d.get("streams") or []}

def archive_one(source: dict[str,str], out: Path):
    errors=[]
    for base in INSTANCES:
        instance=base.rstrip("/")
        rv=out/f".{source['name']}.video.mp4"; ra=out/f".{source['name']}.audio.m4a"; final=out/f"{source['name']}.mp4"
        try:
            meta=get_metadata(instance,source); vf,af=select_formats(meta); duration=int(meta["lengthSeconds"])
            vb,vp=probe(instance,source["id"],vf["itag"]); ab=ap=None
            if af is not None: ab,ap=probe(instance,source["id"],af["itag"])
            print(f"SOURCE_SELECTED {source['id']} {meta['title']} {duration}s {instance} {vf.get('resolution') or vf.get('qualityLabel')}",flush=True)
            vd=download(instance,source["id"],vf["itag"],vb,rv); ad=None
            try:
                if af is not None and ab is not None:
                    ad=download(instance,source["id"],af["itag"],ab,ra)
                    cmd=["ffmpeg","-hide_banner","-loglevel","error","-y","-i",str(rv),"-i",str(ra),"-map","0:v:0","-map","1:a:0","-c","copy","-movflags","+faststart",str(final)]
                    m=subprocess.run(cmd,capture_output=True,text=True,timeout=max(600,duration*3))
                    if m.returncode: raise RuntimeError(f"FFmpeg mux failed: {m.stderr[-1200:]}")
                else: shutil.copy2(rv,final)
            finally: rv.unlink(missing_ok=True); ra.unlink(missing_ok=True)
            media=probe_media(final); coverage=media["duration_seconds"]/duration; kinds={x.get("codec_type") for x in media["streams"]}
            if coverage<0.98 or "video" not in kinds: final.unlink(missing_ok=True); raise RuntimeError(f"media validation failed coverage={coverage:.4f}, streams={kinds}")
            h=hashlib.sha256()
            with final.open("rb") as f:
                for block in iter(lambda:f.read(8*1024*1024),b""): h.update(block)
            return {"name":source["name"],"video_id":source["id"],"youtube_url":f"https://www.youtube.com/watch?v={source['id']}","usage_policy":source["policy"],"expected_title":source["expected"],"actual_title":meta["title"],"duration_metadata_seconds":duration,"duration_ffprobe_seconds":round(media["duration_seconds"],4),"duration_coverage":round(coverage,5),"file_name":final.name,"file_bytes":final.stat().st_size,"file_sha256":h.hexdigest(),"video_stream":{"itag":str(vf["itag"]),"resolution":vf.get("resolution") or vf.get("qualityLabel"),"bytes":vb,"probe":vp,"download":vd},"audio_stream":None if af is None else {"itag":str(af["itag"]),"bytes":ab,"probe":ap,"download":ad},"media_probe":media,"invidious_instance":instance,"status":"full_stream_verified"}
        except Exception as e:
            errors.append({"instance":instance,"error":type(e).__name__+": "+str(e)[:2000]})
            rv.unlink(missing_ok=True); ra.unlink(missing_ok=True); final.unlink(missing_ok=True)
            print(f"INSTANCE_FAILED {source['id']} {instance}: {type(e).__name__}: {e}",flush=True)
    raise RuntimeError("all Invidious instances failed: "+json.dumps(errors))

def main():
    out=Path("wesker-youtube-source-archive").resolve(); out.mkdir(parents=True,exist_ok=True)
    manifest={"purpose":"full source MP4 archive via the same Invidious local proxy and HTTP Range method used by successful S08 capture","source_count":len(SOURCES),"no_training_performed":True,"mixed_compilation_policy":"review-only, excluded from training","solo_gameplay_policy":"Wesker is the player-controlled character; enemy motions must not be relabeled as Wesker","cutscene_policy":"actor isolation is required shot by shot","sources":[],"failures":[]}
    for source in SOURCES:
        print(f"SOURCE_START {source['id']} {source['name']}",flush=True)
        try:
            row=archive_one(source,out); manifest["sources"].append(row)
            print(f"SOURCE_COMPLETE {source['id']} bytes={row['file_bytes']} sha256={row['file_sha256']}",flush=True)
        except Exception as e:
            manifest["failures"].append({"name":source["name"],"video_id":source["id"],"error":type(e).__name__+": "+str(e)[:3000]})
            print(f"SOURCE_FAILED {source['id']}: {type(e).__name__}: {e}",flush=True)
    manifest["completed_sources"]=len(manifest["sources"])
    manifest["status"]="complete" if len(manifest["sources"])==len(SOURCES) and not manifest["failures"] else "partial_or_failed"
    (out/"source_archive_manifest.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
    (out/"README.md").write_text("# Wesker YouTube source archive\n\nAll MP4 sources were downloaded through the Invidious local proxy with HTTP 206 verification, FFprobe duration validation and SHA-256 integrity checks.\n\nThe mixed compilation is review-only; solo gameplay enemies are not Wesker; cutscenes require per-shot actor isolation.\n",encoding="utf-8")
    print(json.dumps({"status":manifest["status"],"completed_sources":manifest["completed_sources"],"failures":manifest["failures"]},indent=2),flush=True)
    return 0 if manifest["status"]=="complete" else 1

if __name__=="__main__":
    raise SystemExit(main())
