import html from "./dashboard.html";

const now = () => Math.floor(Date.now()/1000);
const json = (body, status=200) => Response.json(body, {status,headers:{"Cache-Control":"no-store"}});
const ok = (v,n=160) => typeof v === "string" && v.length > 0 && v.length <= n;
const slug = v => ok(v,100) && /^[\w.:-]+$/.test(v);
const digest=async text=>Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",new TextEncoder().encode(text))),v=>v.toString(16).padStart(2,"0")).join("");
const compact = v => JSON.stringify(v ?? {});
async function equals(a,b) {
 if (!a || !b || a.length>600) return false;
 const utf8 = new TextEncoder();
 const [x,y] = await Promise.all([a,b].map(s=>crypto.subtle.digest("SHA-256",utf8.encode(s))));
 const p=new Uint8Array(x),q=new Uint8Array(y);let diff=0;
 for(let i=0;i<p.length;i++)diff|=p[i]^q[i];return diff===0;
}
async function event(db,id,action,detail) {
 await db.prepare("INSERT INTO event(task_id,action,at,detail) VALUES(?,?,?,?)").bind(id,action,now(),compact(detail)).run();
}
async function body(req) {
 const t=await req.text();
 if(t.length>500000)throw Error("Request too large");
 const value=JSON.parse(t);
 if(!value || typeof value!=="object" || Array.isArray(value))throw Error("Invalid request");
 return value;
}
async function status(db) {
 const month=new Date().toISOString().slice(0,7);
 const start=Date.parse(month+"-01T00:00:00Z")/1000;
 const [resources,tasks,events,usage,control,holds,metrics,exports,monthly]=await db.batch([
  db.prepare("SELECT * FROM resource ORDER BY kind,id"),
  db.prepare("SELECT id,kind,state,updated,worker,attempts,progress,expires,result FROM task ORDER BY updated DESC LIMIT 40"),
  db.prepare("SELECT * FROM event ORDER BY id DESC LIMIT 50"),
  db.prepare(`SELECT credential,quota_group,model,quota_day,status,count(*) AS calls,
      sum(coalesce(input_tokens,0)) AS input, sum(coalesce(output_tokens,0)) AS output
      FROM request_usage GROUP BY credential,quota_group,model,quota_day,status ORDER BY quota_day DESC LIMIT 100`),
  db.prepare("SELECT name,value FROM control WHERE name='paused' OR name LIKE 'stage:%'"),
  db.prepare(`SELECT scope,model,until FROM quota_hold WHERE until>?
     UNION ALL SELECT 'Key '||credential,model,until FROM credential_hold WHERE until>? ORDER BY until`).bind(now(),now()),
  db.prepare(`SELECT kind,state,count(*) AS count FROM task GROUP BY kind,state ORDER BY kind,state`),
  db.prepare(`SELECT t.id,t.payload,t.result,t.updated,u.state AS upload_state,
    CASE WHEN u.state='done' THEN json_extract(u.result,'$.youtube_id') END AS youtube_id
    FROM task t LEFT JOIN task u ON u.id='publish:'||json_extract(t.result,'$.sha256')
    WHERE t.state='done' AND t.kind IN ('assemble_legacy','assemble_written') ORDER BY t.updated DESC LIMIT 20`),
  db.prepare(`SELECT model,count(*) AS calls,sum(status='200') AS succeeded,
     sum(status='429') AS limited,sum(status IN ('502','503','504')) AS unavailable,
     sum(coalesce(input_tokens,0)) AS input,sum(coalesce(output_tokens,0)) AS output
     FROM request_usage WHERE at>=? GROUP BY model ORDER BY calls DESC,model`).bind(start)
 ]);
 const videos=exports.results.map(({payload,...video})=>({...video,chapters:coveredChapters(JSON.parse(payload))}));
 return json({resources:resources.results,tasks:tasks.results,events:events.results,usage:usage.results,month,monthly:monthly.results,paused:control.results.some(x=>x.name==="paused"&&x.value==="1"),paused_stages:control.results.filter(x=>x.name.startsWith("stage:")&&x.value==="1").map(x=>x.name.slice(6)),holds:holds.results,metrics:metrics.results,exports:videos});
}
async function cachedStatus(req, db, ctx) {
 if(!globalThis.caches)return status(db);
 const key=new Request(new URL("/.internal/dashboard-summary-v1",req.url));
 const cache=caches.default;
 const previous=await cache.match(key);
 if(previous)return new Response(previous.body,{headers:{"Content-Type":"application/json","Cache-Control":"no-store"}});
 const response=await status(db);
 const entry=response.clone();
 ctx.waitUntil(cache.put(key,new Response(entry.body,{headers:{"Content-Type":"application/json","Cache-Control":"max-age=180"}})).catch(()=>{}));
 return response;
}
async function dashboardLive(db, health) {
 const [tasks,control]=await db.batch([
  db.prepare(`WITH recent AS (
    SELECT task_id FROM event WHERE task_id IS NOT NULL ORDER BY id DESC LIMIT 70
   ), active AS (
    SELECT id FROM task WHERE state='running' LIMIT 24
   )
   SELECT id,kind,state,updated,worker,attempts,progress,expires,
          CASE WHEN length(result)<=8192 THEN result ELSE json_object('reason',json_extract(result,'$.reason')) END AS result
   FROM task WHERE id IN (SELECT task_id FROM recent UNION SELECT id FROM active)
   ORDER BY updated DESC LIMIT 40`),
  db.prepare("SELECT name,value FROM control WHERE name='paused' OR name LIKE 'stage:%'"),
 ]);
 return json({
  tasks:tasks.results,health,
  paused:control.results.some(x=>x.name==="paused"&&x.value==="1"),
  paused_stages:control.results.filter(x=>x.name.startsWith("stage:")&&x.value==="1").map(x=>x.name.slice(6)),
 });
}
const hex = s => typeof s==="string" && /^[a-f0-9]{64}$/.test(s);
const hostedSlot = value => Number.isInteger(value) && value >= 2 && value <= 8;
const anySlot = value => value === 1 || hostedSlot(value);
const profileList = values => Array.isArray(values) && values.length <= 7 &&
  values.every(hostedSlot) && new Set(values).size === values.length;
const durationRange = values => Array.isArray(values) && values.length===2 &&
  values.every(value=>Number.isInteger(value)&&value>=5&&value<=180) && values[0]<=values[1];
const projectStages={
 download:["archive_chapter","colab_discover","colab_download"],
 reading:["read_page"],
 upscale:["colab_upscale"],
 writing:["write_unit"],
 presentation:["write_editorial"],
 voice:["tts"],
 render:["render_written","render_legacy"],
 videos:["assemble_written","assemble_legacy","publish_private"],
};
const partSpec = d => d && hex(d.manifest) && /^[a-f0-9]{12}$/.test(d.manga) && /^part-[0-9]{3,}$/.test(d.part) && hostedSlot(d.drive_slot);
const seriesURL=v=>ok(v,160) && /^https:\/\/weebcentral\.com\/series\/[A-Za-z0-9]+(?:\/[A-Za-z0-9_-]+)?$/.test(v);
const chapterURL=v=>ok(v,160) && /^https:\/\/weebcentral\.com\/chapters\/[A-Za-z0-9]+(?:\/[A-Za-z0-9_-]+)?$/.test(v);
const animeUpscale="animevideo-v3-4x";
const validUpscale=v=>v===undefined || v===animeUpscale;
const editorialSettings=v=>v===undefined || (v && typeof v==="object" &&
 ["intro","outro","credits"].every(key=>typeof v[key]==="string"&&v[key].length<=360)&&
 ["cta","intro_direction","outro_direction","cta_direction"].every(key=>v[key]===undefined || (typeof v[key]==="string"&&v[key].length<=360))&&
 (v.include_outro===undefined || typeof v.include_outro==="boolean")&&
 (v.card_style===undefined || ['manga','paper'].includes(v.card_style))&&
 ["recap","subscribe"].every(key=>typeof v[key]==="boolean"));
const releaseSettings=p=> (p.release_mode===undefined || ["parts_and_full","full_only"].includes(p.release_mode)) &&
 (p.cleanup_after_upload===undefined || typeof p.cleanup_after_upload==="boolean");
const valid = {
 "render_legacy": p=>partSpec(p) && /^unit-[0-9]{4,}$/.test(p.unit),
 "assemble_legacy": partSpec,
 "colab_upscale": p=>p && (hex(p.sha256) ||
    (Array.isArray(p.inputs) && p.inputs.length>0 && p.inputs.length<=18 && p.inputs.every(hex) && new Set(p.inputs).size===p.inputs.length)) &&
    anySlot(p.colab_slot) && hostedSlot(p.drive_slot) && validUpscale(p.upscale_model) &&
    (p.upscale_profiles===undefined || (profileList(p.upscale_profiles) && p.upscale_profiles.includes(p.colab_slot))),
 "colab_discover": p=>p && seriesURL(p.url) && hostedSlot(p.colab_slot) && hostedSlot(p.drive_slot) &&
   (p.upscale_profiles===undefined || profileList(p.upscale_profiles)) &&
   validUpscale(p.upscale_model) &&
   editorialSettings(p.editorial) && releaseSettings(p) &&
   (p.part_minutes===undefined || durationRange(p.part_minutes)) &&
   (p.download_profiles===undefined || (profileList(p.download_profiles) && p.download_profiles.includes(p.colab_slot))),
 "colab_download": p=>p && seriesURL(p.url) && chapterURL(p.chapter_url) &&
   hostedSlot(p.colab_slot) && hostedSlot(p.drive_slot),
 "tts": p=>p && typeof p.text==="string" && p.text.trim().length>0 && p.text.length<=10000 &&
    p.text.trim().split(/\s+/).length<=1100 && hostedSlot(p.drive_slot),
 "write_unit": p=>p && /^unit-[0-9]{4,}$/.test(p.unit) &&
     Array.isArray(p.readings) && p.readings.length>0 && p.readings.length<=36 &&
     p.readings.every(id=>ok(id,240)&&id.startsWith("read:")) &&
     Array.isArray(p.previous) && p.previous.length<=12 &&
     p.previous.every(id=>ok(id,240)&&id.startsWith("write:")) &&
     Array.isArray(p.chapters) && p.chapters.length>0 && p.chapters.length<=36 &&
     p.chapters.every(ch=>ok(ch,100)),
 "render_written": p=>p && hostedSlot(p.drive_slot),
 "assemble_written": p=>p && hostedSlot(p.drive_slot),
 "publish_private": p=>p && hostedSlot(p.drive_slot),
 "probe": p=>p && Object.keys(p).length===0,
 "transcribe": p=>p && /^[a-f0-9]{64}$/.test(p.sha256) && (p.drive_slot===undefined || anySlot(p.drive_slot)),
 "read_page": p=>p && /^[a-f0-9]{64}$/.test(p.sha256) && slug(p.page_id) && (p.drive_slot === undefined || anySlot(p.drive_slot))
};
const projectGate=`AND (
 NOT EXISTS (SELECT 1 FROM project_task pt WHERE pt.task_id=task.id)
 OR EXISTS (SELECT 1 FROM project_task pt WHERE pt.task_id=task.id AND
   NOT EXISTS (SELECT 1 FROM control WHERE name='project:'||pt.project AND value IN ('paused','archived')))
)`;
function coveredChapters(payload){
 // Verified against the frozen 7th Time Loop Part 1 scope, which includes Chapter 5.5.
 if(payload.manga==="5263eb4241b5"&&payload.part==="part-001"){
  return ["1","2","3","4","5","5.5","6","7","8","9"].map(number=>"Chapter "+number);
 }
 return [...new Set((payload.scope?.units||[]).flatMap(unit=>unit.chapters||[]))];
}
async function desktopProjects(db) {
 const projects=await db.prepare(`SELECT t.id,t.kind,t.payload,t.state,c.value AS disposition,r.value AS cleanup,
  CASE WHEN json_extract(f.value,'$.final_verified')=1 AND json_extract(t.payload,'$.cleanup_after_upload')=0 THEN 'Ready for cleanup'
       WHEN json_extract(f.value,'$.final_verified')=1 THEN 'Cleaning up'
       WHEN json_extract(f.value,'$.youtube_id') IS NOT NULL THEN 'Waiting for YouTube processing'
       WHEN json_extract(f.value,'$.final_export') IS NOT NULL THEN 'Uploading full video'
       WHEN f.name IS NOT NULL THEN 'Compiling full video'
       WHEN p.name IS NOT NULL AND json_array_length(p.value)=(SELECT count(*) FROM task part
           WHERE part.kind='assemble_written' AND part.state='done' AND json_extract(part.payload,'$.series')=t.id)
         AND NOT EXISTS(SELECT 1 FROM project_task owner JOIN task member ON member.id=owner.task_id
           WHERE owner.project=t.id AND member.state NOT IN ('done','omitted','archived')) THEN 'Ready to finalize'
       WHEN p.name IS NOT NULL THEN 'Waiting for final parts' END AS finalization,
  coalesce(json_array_length(t.result,'$.chapters'),0) AS chapters
  FROM task t LEFT JOIN control c ON c.name='project:'||t.id
  LEFT JOIN control r ON r.name='project_cleanup:'||t.id
  LEFT JOIN control f ON f.name='retirement:'||t.id
  LEFT JOIN control p ON p.name='release-plan:'||t.id
  WHERE t.kind IN ('archive_catalog','colab_discover') ORDER BY t.updated DESC`).all();
 const counts=await db.prepare(`SELECT pt.project,t.kind,t.state,count(*) AS count
  FROM project_task pt JOIN task t ON t.id=pt.task_id GROUP BY pt.project,t.kind,t.state`).all();
 const exports=await db.prepare(`SELECT pt.project,t.payload,json_extract(t.result,'$.duration') AS duration
  FROM project_task pt JOIN task t ON t.id=pt.task_id
  WHERE t.kind IN ('assemble_legacy','assemble_written') AND t.state='done'`).all();
 const footage=await db.prepare(`SELECT pt.project,count(*) AS units,
   coalesce(sum(json_extract(t.result,'$.duration')),0) AS seconds
   FROM project_task pt JOIN task t ON t.id=pt.task_id
   WHERE t.kind='render_written' AND t.state='done' AND NOT EXISTS(
     SELECT 1 FROM dependency dp JOIN task part ON part.id=dp.task_id
     WHERE dp.prerequisite=t.id AND part.kind='assemble_written' AND part.state='done'
   ) GROUP BY pt.project`).all();
 return json({projects:projects.results.map(row=>{
  const data=JSON.parse(row.payload);
  const videos=exports.results.filter(video=>video.project===row.id);
  const parts=videos.map(video=>coveredChapters(JSON.parse(video.payload)));
  const covered=[...new Set(parts.flat())];
  const prior=videos.filter(video=>!JSON.parse(video.payload).scope)
                    .flatMap(video=>coveredChapters(JSON.parse(video.payload)));
  const building=footage.results.find(item=>item.project===row.id);
  return {id:row.id,title:data.title||data.url,drive:data.drive_slot,state:row.disposition||row.state,
          download_profiles:data.download_profiles||(data.colab_slot?[data.colab_slot]:[]),
          part_minutes:data.part_minutes||[45,60],upscaling:Boolean(data.upscale_profiles?.length),
          upscale_model:data.upscale_model||null,
          editorial:data.editorial||null,
          release_mode:data.release_mode||"parts_and_full", cleanup_after_upload:data.cleanup_after_upload!==false,
          finalization:row.finalization,
          cleanup:row.cleanup?JSON.parse(row.cleanup):null,
          unassembled_units:building?.units||0,unassembled_seconds:building?.seconds||0,
          chapter_total:row.chapters+new Set(prior).size,chapters_in_videos:covered.length,
          video_seconds:videos.reduce((sum,video)=>sum+(video.duration||0),0),parts:videos.length,
          counts:counts.results.filter(task=>task.project===row.id)};
 })});
}
async function handle(req,env,ctx) {
 const url=new URL(req.url), auth=req.headers.get("Authorization") || "";
 const worker=url.pathname.startsWith("/worker/");
 const production={
  "/worker/production-write":"/api/write",
  "/worker/production-upscale":"/api/queue",
  "/worker/production-render":"/api/render-written",
  "/worker/production-assemble":"/api/assemble-written",
 };
 const path=production[url.pathname]??url.pathname;
 const allowed=worker ? await equals(auth,"Bearer "+env.WORKER_TOKEN)
 : await equals(auth,"Basic "+btoa("operator:"+env.OPERATOR_PASSWORD));
 if(!(worker?env.WORKER_TOKEN:env.OPERATOR_PASSWORD)||!allowed) {
  return new Response("Authentication required",{status:401,headers:worker?{}:{"WWW-Authenticate":'Basic realm="Manga Studio VNext"',"Cache-Control":"no-store"}});
 }
 const db=env.DB;
 if(!worker && req.method==="GET") {
  if(path==="/")return new Response(env.DESKTOP?html.replace('<html lang="en">',env.REPORT_ONLY?'<html lang="en" data-desktop="true" data-report="true">':'<html lang="en" data-desktop="true">'):html,{headers:{"Content-Type":"text/html;charset=utf-8","Cache-Control":"no-store","X-Frame-Options":"DENY","Referrer-Policy":"no-referrer"}});
  if(path==="/api/status")return cachedStatus(req,db,ctx);
  if(path==="/api/live")return dashboardLive(db,env.desktopHealth?.());
  if(path==="/api/projects"&&env.DESKTOP)return desktopProjects(db);
  if(path==="/api/project-chapters"&&env.DESKTOP){
   const project=url.searchParams.get("project");
   if(!ok(project,240))return json({error:"Invalid manga project"},400);
   const catalog=await db.prepare("SELECT result FROM task WHERE id=? AND kind IN ('archive_catalog','colab_discover')").bind(project).first();
   if(!catalog)return json({error:"Manga project was not found"},404);
   const chapters=(JSON.parse(catalog.result||"{}").chapters||[]).map(chapter=>({name:chapter.name,work:{}}));
   const named=new Map(chapters.map(chapter=>[chapter.name,chapter.work]));
   const rows=await db.prepare(`SELECT t.kind,t.state,l.label,
    coalesce(json_extract(t.payload,'$.chapters[0]'),json_extract(w.payload,'$.chapters[0]')) AS chapter
    FROM project_task p JOIN task t ON t.id=p.task_id
    LEFT JOIN project_task_label l ON l.project=p.project AND l.task_id=t.id
    LEFT JOIN task w ON w.id=json_extract(t.payload,'$.writer')
    WHERE p.project=? AND t.kind IN ('archive_chapter','colab_download','read_page','write_unit','write_editorial','render_written')`).bind(project).all();
   for(const row of rows.results){
    const chapter=named.get(row.chapter||(row.label||"").split(" / Page ")[0]);
    if(!chapter)continue;
    const stage=Object.keys(projectStages).find(key=>projectStages[key].includes(row.kind));
    const work=chapter[stage]??={done:0,total:0};
    work.total++;
    if(row.state==="done"||row.state==="omitted")work.done++;
   }
   return json({chapters});
  }
  if(path==="/api/active-work"&&env.DESKTOP){
   const rows=await db.prepare(`SELECT t.id,t.kind,t.worker,t.progress,t.updated,t.expires,
    json_extract(t.payload,'$.colab_slot') AS colab_slot,json_extract(t.payload,'$.drive_slot') AS drive,
    coalesce(l.label,json_extract(t.payload,'$.chapters[0]'),json_extract(t.payload,'$.unit'),
             json_extract(t.payload,'$.part'),json_extract(t.payload,'$.page_id')) AS subject,
    (SELECT json_extract(project.payload,'$.title') FROM project_task pt
     JOIN task project ON project.id=pt.project WHERE pt.task_id=t.id ORDER BY pt.project LIMIT 1) AS title
    FROM task t LEFT JOIN project_task_label l ON l.task_id=t.id
    WHERE t.state='running' GROUP BY t.id ORDER BY t.updated DESC LIMIT 30`).all();
   return json({tasks:rows.results});
  }
  if(path==="/api/project-tasks"&&env.DESKTOP) {
   const project=url.searchParams.get("project"), state=url.searchParams.get("state")||"all";
   const stage=url.searchParams.get("stage")||"download";
   if(!ok(project,240)||!["all","queued","running","review","done","omitted","held","paused"].includes(state))
    return json({error:"Invalid project task filter"},400);
   if(!Object.hasOwn(projectStages,stage))return json({error:"Invalid project stage"},400);
   const offset=Number(url.searchParams.get("offset")||0);
   if(!Number.isInteger(offset)||offset<0||offset>100000)return json({error:"Invalid task offset"},400);
   const rows=await db.prepare(`SELECT t.id,t.kind,t.state,t.progress,t.updated,t.due,t.worker,
         json_extract(t.payload,'$.unit') AS unit,
         json_extract(t.payload,'$.colab_slot') AS colab_slot,
         json_extract(t.result,'$.duration') AS duration,
         json_extract(t.result,'$.drive_file_id') AS drive_file_id,
         coalesce(label.label,json_extract(t.payload,'$.chapters[0]'),
                  (SELECT json_extract(w.payload,'$.chapters[0]') FROM task w WHERE w.id=json_extract(t.payload,'$.writer')),
                  (SELECT json_extract(render.payload,'$.unit') FROM dependency dep JOIN task render ON render.id=dep.task_id
                   WHERE dep.prerequisite=t.id AND t.kind='tts' AND render.kind='render_written' ORDER BY render.id LIMIT 1),
                  json_extract(t.payload,'$.page_id'),json_extract(t.payload,'$.unit'),
                  json_extract(t.payload,'$.part'),json_extract(t.result,'$.chapter')) AS subject,
         coalesce(json_extract(t.result,'$.reason'),json_extract(t.result,'$.error')) AS reason
    FROM project_task pt JOIN task t ON t.id=pt.task_id
    LEFT JOIN project_task_label label ON label.project=pt.project AND label.task_id=t.id
    WHERE pt.project=? AND (?='all' OR t.state=?) AND t.kind IN (SELECT value FROM json_each(?))
    ORDER BY CASE t.state WHEN 'review' THEN 0 WHEN 'running' THEN 1 WHEN 'held' THEN 2
              WHEN 'queued' THEN 3 ELSE 4 END,t.updated DESC,t.id LIMIT 17 OFFSET ?`)
    .bind(project,state,state,compact(projectStages[stage]),offset).all();
   return json({tasks:rows.results.slice(0,16),more:rows.results.length>16});
  }
 }
 if(req.method!=="POST")return json({error:"Unknown endpoint"},404);
 if(!worker && (req.headers.get("X-Studio-Control")!=="1" || req.headers.get("Origin")!==url.origin))return json({error:"Invalid operator request"},403);
 let d;
 try{d=await body(req)}catch{return json({error:"Invalid request body"},400);}
 const t=now();
 const unconfirmedGeneration=`state='review' AND kind IN ('read_page','write_unit','tts')
   AND json_extract(result,'$.error')='Lease expired repeatedly'
   AND EXISTS(SELECT 1 FROM request_usage u WHERE u.task_id=task.id AND u.settled IS NULL)`;
 const recoverableGeneration=`state='review' AND updated<=? AND kind IN ('read_page','write_unit','tts')
   AND ((json_extract(result,'$.reason') LIKE 'Writer acceptance is unknown%' OR
        json_extract(result,'$.reason') LIKE 'Provider acceptance is unknown%' OR
        json_extract(result,'$.reason') LIKE 'Speech request acceptance is unknown%')
   AND (SELECT count(*) FROM request_usage WHERE task_id=task.id AND status='unknown')=1
   AND NOT EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND settled IS NULL)
   OR (json_extract(result,'$.error')='Lease expired repeatedly'
      AND (SELECT count(*) FROM request_usage WHERE task_id=task.id AND (status='unknown' OR settled IS NULL))=1
      AND EXISTS(SELECT 1 FROM request_usage WHERE task_id=task.id AND settled IS NULL)))`;
 const gpuAvailable=`AND (task.kind<>'colab_upscale' OR NOT EXISTS(SELECT 1 FROM control
   WHERE name='colab-gpu:'||json_extract(task.payload,'$.colab_slot') AND CAST(value AS INTEGER)>unixepoch()))`;
 if(path==="/worker/ready"){
  const rows=await db.prepare(`SELECT kind,CAST(json_extract(payload,'$.colab_slot') AS INTEGER) AS profile,count(*) AS count FROM task
    WHERE (((state='queued' AND due<=?) OR (state='running' AND expires<=?)) AND attempts<3 OR (${recoverableGeneration}))
      ${env.DESKTOP?projectGate:""}
      ${gpuAvailable}
      AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind) AND value='1')
      AND NOT EXISTS(SELECT 1 FROM dependency dep JOIN task needed ON needed.id=dep.prerequisite
        WHERE dep.task_id=task.id AND needed.state!='done'
          AND NOT (task.kind IN ('write_unit','render_written') AND needed.kind='read_page' AND needed.state='omitted')
          AND NOT (task.kind='write_unit' AND needed.kind='read_page' AND needed.state='review'
            AND needed.id NOT IN (SELECT value FROM json_each(task.payload,'$.readings'))
            AND EXISTS(SELECT 1 FROM event WHERE task_id=needed.id AND action='source_transfer_retry_v1')))
    GROUP BY kind,profile`).bind(t,t,t-600).all();
  return json({kinds:rows.results});
 }
 if(path==="/worker/production-series"){
  const series=await db.prepare("SELECT id,payload,result FROM task WHERE kind IN ('colab_discover','archive_catalog') AND state='done' AND json_extract(payload,'$.production')=1 AND NOT EXISTS(SELECT 1 FROM control WHERE name='project:'||task.id AND value IN ('paused','archived'))").all();
  return json({series:series.results});
 }
 if(path==="/worker/production-frozen"){
  if(!ok(d.series,240))return json({error:"Invalid production series"},400);
  const rows=await db.prepare("SELECT json_extract(payload,'$.scope') AS scope,json_extract(payload,'$.renders') AS renders FROM task WHERE kind='assemble_written' AND json_extract(payload,'$.series')=? ORDER BY json_extract(payload,'$.part')")
    .bind(d.series).all();
  return json({parts:rows.results.map(row=>JSON.parse(row.scope)),renders:rows.results.flatMap(row=>JSON.parse(row.renders||"[]"))});
 }
 if(path==="/worker/production-state"){
  if(!Array.isArray(d.ids)||d.ids.length>150||d.ids.some(id=>!ok(id,240)))return json({error:"Invalid production receipt IDs"},400);
  const result=await db.prepare(`SELECT id,state,
    CASE WHEN kind IN ('colab_download','archive_chapter','render_written','write_editorial') AND state='done'
      OR kind='write_unit' AND state='omitted' THEN result END AS result
    FROM task WHERE id IN (SELECT value FROM json_each(?))`).bind(compact(d.ids)).all();
  return json({tasks:result.results});
 }
 if(path==="/worker/production-editorial"){
  const roles=['intro','outro','cta'];
  if(!ok(d.series,240)||!ok(d.title,200)||!d.directions||!Object.keys(d.directions).length||
     Object.entries(d.directions).some(([role,text])=>!roles.includes(role)||!ok(text,360)))
   return json({error:"Invalid presentation directions"},400);
  if(!await db.prepare("SELECT 1 FROM task WHERE id=? AND kind IN ('archive_catalog','colab_discover')").bind(d.series).first())
   return json({error:"Project was not found"},404);
  const spec={series:d.series,title:d.title,directions:Object.fromEntries(roles.filter(role=>d.directions[role]).map(role=>[role,d.directions[role]]))};
  const id='editorial:'+await digest(compact(spec));
  await db.batch([
   db.prepare("UPDATE task SET state='archived',updated=? WHERE kind='write_editorial' AND json_extract(payload,'$.series')=? AND id<>? AND state IN ('queued','review')")
     .bind(t,d.series,id),
   db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,due,updated) VALUES(?,'write_editorial',?,?,?)")
     .bind(id,compact(spec),t,t),
   db.prepare("UPDATE task SET state='queued',due=?,updated=?,attempts=0 WHERE id=? AND state='archived'").bind(t,t,id),
   db.prepare("INSERT OR IGNORE INTO project_task(project,task_id) VALUES(?,?)").bind(d.series,id),
  ]);
  const row=await db.prepare("SELECT state,result FROM task WHERE id=?").bind(id).first();
  return json(row);
 }
 if(path==="/api/import-series") {
  if(!hex(d.manifest)||!ok(d.title,200)||(d.lead!=null&&!hex(d.lead))||
     (d.first_part!==undefined&&(!Number.isInteger(d.first_part)||d.first_part<1||d.first_part>999))||!Array.isArray(d.chapters)||!d.chapters.length||d.chapters.length>100||
     !hostedSlot(d.drive_slot)||!Array.isArray(d.upscale_profiles)||d.upscale_profiles.length>7||
     d.upscale_profiles.some(profile=>!hostedSlot(profile))||
     d.chapters.some(ch=>!slug(ch.key)||!ok(ch.name,150)||!Array.isArray(ch.artifacts)||!ch.artifacts.length||
       ch.artifacts.length>500||ch.artifacts.some(page=>!hex(page.sha256)||!Number.isInteger(page.bytes)||page.bytes<=0||
         (page.evidence!==null&&!hex(page.evidence)))))return json({error:"Invalid frozen source archive"},400);
  if(new Set(d.chapters.map(ch=>ch.key)).size!==d.chapters.length)return json({error:"Duplicate chapters"},400);
  const id="archive-catalog:"+d.manifest+":"+d.chapters[0].key+":"+d.drive_slot;
  const index=await Promise.all(d.chapters.map(async ch=>({
     name:ch.name,url:ch.key,id:"archive_chapter:"+await digest(compact([ch.key,d.drive_slot])),
     prefix:(await digest(ch.key)).slice(0,24),artifacts:ch.artifacts,
  })));
  const spec={production:true,archive:"legacy",title:d.title,drive_slot:d.drive_slot,upscale_profiles:d.upscale_profiles,first_part:d.first_part??1,lead:d.lead??null};
  const catalogue={chapters:index.map(({name,url})=>({name,url}))};
  const packed=compact(index);
  await db.batch([
   db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,result,state,due,updated,progress) VALUES(?,'archive_catalog',?,?,'done',?,?,100)")
     .bind(id,compact(spec),compact(catalogue),t,t),
   db.prepare(`INSERT OR IGNORE INTO task(id,kind,payload,result,state,due,updated,progress)
      SELECT json_extract(value,'$.id'),'archive_chapter','{}',json_object('artifacts',json_extract(value,'$.artifacts')),
      'done',?,?,100 FROM json_each(?)`).bind(t,t,packed),
   db.prepare(`INSERT INTO task(id,kind,payload,state,due,updated,priority)
      SELECT 'read:'||page||':'||sha,'read_page',
      json_object('page_id',page,'sha256',sha,'archive','legacy','drive_slot',1,'evidence_sha256',evidence),'queued',?,?,priority
      FROM (SELECT json_extract(c.value,'$.prefix')||'-p'||printf('%03d',CAST(p.key AS INTEGER)+1) page,
         json_extract(p.value,'$.sha256') AS sha,json_extract(p.value,'$.evidence') AS evidence,10+CAST(c.key AS INTEGER) AS priority
         FROM json_each(?) c,json_each(json_extract(c.value,'$.artifacts')) p)
      WHERE 1 ON CONFLICT(id) DO UPDATE SET priority=excluded.priority WHERE task.state='queued'`).bind(t,t,packed),
  ]);
  return json({id,chapters:index.length},202);
 }
 if(path==="/api/part") {
  if(!partSpec(d) || !Array.isArray(d.units) || !d.units.length || d.units.length>25 ||
     d.units.some(unit=>typeof unit!=="string"||!/^unit-[0-9]{4,}$/.test(unit)) ||
     new Set(d.units).size!==d.units.length)return json({error:"Invalid frozen part inputs"},400);
  const base={manifest:d.manifest,manga:d.manga,part:d.part,drive_slot:d.drive_slot};
  const prefix="part:"+d.manifest+":"+d.manga+":"+d.part+":"+d.drive_slot;
  const id=prefix+":assembly", dependencies=d.units.map(unit=>prefix+":"+unit);
  const existing=await db.prepare("SELECT payload FROM task WHERE id=?").bind(id).first();
  if(existing){
   if(JSON.stringify(JSON.parse(existing.payload).units)!==JSON.stringify(d.units))
    return json({error:"This part already has a different frozen unit list"},409);
   return json({id,dependencies,reused:true});
  }
  const add=(id,kind,payload)=>db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,state,due,updated,priority) VALUES(?,?,?,'queued',?,?,0)").bind(id,kind,compact(payload),t,t);
  await db.batch([
   ...d.units.map((unit,i)=>add(dependencies[i],"render_legacy",{...base,unit})),
   add(id,"assemble_legacy",{...base,units:d.units,dependencies}),
   ...dependencies.map(child=>db.prepare("INSERT OR IGNORE INTO dependency VALUES(?,?)").bind(id,child))
  ]);
  await event(db,id,"part_queued",{units:d.units.length});
  return json({id,dependencies},202);
 }
 if(path==="/api/write") {
  const p=d.payload;
  if(!valid.write_unit(p))return json({error:"Invalid ordered writer inputs"},400);
  const sources=[...p.readings,...p.previous];
  if(new Set(sources).size!==sources.length)return json({error:"Duplicate writer dependencies"},400);
  const known=await db.prepare("SELECT id FROM task WHERE id IN (SELECT value FROM json_each(?))").bind(compact(sources)).all();
  if(known.results.length!==sources.length)return json({error:"Writer dependencies must be registered first"},409);
  if(p.lead!=null&&!hex(p.lead))return json({error:"Invalid archived handoff"},400);
  const spec={unit:p.unit,chapters:p.chapters,readings:p.readings,previous:p.previous,...(p.lead?{lead:p.lead}:{})};
  const id="write:"+await digest(compact(spec));
  await db.batch([
   db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,state,due,updated) VALUES(?,'write_unit',?,'queued',?,?)").bind(id,compact(spec),t,t),
   db.prepare("INSERT OR IGNORE INTO dependency SELECT ?,value FROM json_each(?)").bind(id,compact(sources))
  ]);
  return json({id},202);
 }
 if(path==="/api/render-written") {
  if(!ok(d.writer,240)||!d.writer.startsWith("write:")||!hostedSlot(d.drive_slot))
   return json({error:"Select an accepted writer job and a Drive"},400);
  const row=await db.prepare("SELECT payload,result FROM task WHERE id=? AND kind='write_unit' AND state='done'").bind(d.writer).first();
  if(!row)return json({error:"Writer job is awaiting acceptance"},409);
  const spec=JSON.parse(row.payload), draft=JSON.parse(row.result).draft;
  const upscale=d.upscale??null;
  let upscaleModel;
  if(upscale) {
   if(!ok(upscale,240)||!upscale.startsWith("colab_upscale:"))return json({error:"Invalid upscale dependency"},400);
   const gpu=await db.prepare("SELECT payload FROM task WHERE id=? AND kind='colab_upscale' AND json_extract(payload,'$.drive_slot')=?").bind(upscale,d.drive_slot).first();
   if(!gpu)return json({error:"Register the assigned upscale batch first"},409);
   upscaleModel=JSON.parse(gpu.payload).upscale_model;
  }
  const parts=[],maxWords=650;
  let sentences=[],count=0;
  for(const segment of draft.segments) {
   const words=segment.text.trim().split(/\s+/u);
   if(words.length>maxWords)return json({error:"A narration segment exceeds the chunk limit"},409);
   if(count+words.length>maxWords) {parts.push(sentences.join(" "));sentences=[];count=0;}
   sentences.push(words.join(" "));count+=words.length;
  }
  if(sentences.length)parts.push(sentences.join(" "));
  if(!parts.length||parts.length>30||parts.some(text=>!valid.tts({text,drive_slot:d.drive_slot})))
   return json({error:"Unsupported narration length"},409);
  const speech=await Promise.all(parts.map(async text=>"tts:"+d.drive_slot+":"+await digest(text)));
  const id="render:"+d.drive_slot+":"+d.writer.slice(6)+(upscale?":"+(upscaleModel||"upscaled"):"");
  const dependencies=[d.writer,...spec.readings,...new Set(speech),...(upscale?[upscale]:[])];
  await db.batch([
   ...parts.map((text,i)=>db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,due,updated) VALUES(?,'tts',?,?,?)")
     .bind(speech[i],compact({text,drive_slot:d.drive_slot}),t,t)),
   db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,due,updated) VALUES(?,'render_written',?,?,?)")
    .bind(id,compact({writer:d.writer,unit:spec.unit,readings:spec.readings,speech,upscale,upscale_model:upscaleModel,drive_slot:d.drive_slot}),t,t),
   db.prepare("INSERT OR IGNORE INTO dependency SELECT ?,value FROM json_each(?)").bind(id,compact(dependencies)),
  ]);
  return json({id,speech},202);
 }
 if(path==="/api/assemble-written") {
  const list=d.renders;
  if(!hostedSlot(d.drive_slot)||!/^part-[0-9]{3,}$/.test(d.part)||
     !Array.isArray(list)||list.length===0||list.length>100||new Set(list).size!==list.length||
     list.some(id=>!ok(id,240)||!id.startsWith("render:"+d.drive_slot+":")))
   return json({error:"Provide an ordered list of render IDs on the selected Drive"},400);
  const found=await db.prepare("SELECT id,payload FROM task WHERE kind='render_written' AND id IN (SELECT value FROM json_each(?))")
    .bind(compact(list)).all();
  if(found.results.length!==list.length)return json({error:"Register each render before assembly"},409);
  const byId=new Map(found.results.map(row=>[row.id,JSON.parse(row.payload).unit]));
  const units=list.map(id=>byId.get(id));
  if(new Set(units).size!==units.length)return json({error:"Each unit can appear once in a part"},400);
  const spec={part:d.part,drive_slot:d.drive_slot,units,renders:list,...(ok(d.title,200)?{title:d.title}:{})};
  if(d.series!==undefined) {
   if(!ok(d.series,240)||!d.scope||d.scope.units?.length!==units.length||
      !d.scope.units.every((unit,i)=>unit.id===units[i]&&hex(unit.text_sha256)))return json({error:"Invalid frozen part scope"},400);
   const existing=await db.prepare("SELECT payload FROM task WHERE kind='assemble_written' AND json_extract(payload,'$.series')=? AND json_extract(payload,'$.part')=?")
     .bind(d.series,d.part).first();
   if(existing) {
    if(compact(JSON.parse(existing.payload).renders)!==compact(list))return json({error:"This production part is already frozen"},409);
    return json({reused:true});
   }
   spec.series=d.series;spec.scope=d.scope;
  }
  const speech=[];
  if(d.editorial!==undefined){
   const named=['intro','recap','outro','credits','cta'];
   const roles=Object.hasOwn(d.editorial??{},'opening')?['opening','closing']:named;
   if((d.card_style!==undefined&&!['manga','paper'].includes(d.card_style))||!d.editorial||typeof d.editorial!=='object'||Object.entries(d.editorial).some(([key,text])=>
      !roles.includes(key)||typeof text!=='string'||text.length>1600))
    return json({error:"Invalid opening or closing narration"},400);
   spec.editorial={};
   if(d.card_style==='paper')spec.card_style='paper';
   spec.editorial_text={};
   for(const key of roles){
    const text=(d.editorial[key]||'').trim();
    if(!text)continue;
    spec.editorial_text[key]=text;
    const speechId='tts:'+d.drive_slot+':'+await digest(text);
    spec.editorial[key]=speechId;
    speech.push({speechId,text});
   }
  }
  const id="written-part:"+await digest(compact(spec));
  await db.batch([
   ...speech.map(item=>db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,due,updated) VALUES(?,'tts',?,?,?)")
    .bind(item.speechId,compact({text:item.text,drive_slot:d.drive_slot}),t,t)),
   db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,due,updated) VALUES(?,'assemble_written',?,?,?)")
     .bind(id,compact(spec),t,t),
   db.prepare("INSERT OR IGNORE INTO dependency SELECT ?,value FROM json_each(?)").bind(id,compact([...list,...speech.map(item=>item.speechId)])),
  ]);
  return json({id},202);
 }
 if(path==="/api/queue") {
  if(worker&&d.kind!=="colab_upscale")return json({error:"Invalid production worker stage"},400);
  if(!["probe","read_page","transcribe","tts","colab_upscale","colab_download","colab_discover"].includes(d.kind)||!valid[d.kind](d.payload))return json({error:"Invalid task"},400);
  const identity=[d.payload.sha256||d.payload.inputs||d.payload.chapter_url||d.payload.url,d.payload.drive_slot];
  if(d.kind==="colab_upscale"&&d.payload.upscale_model)identity.push(d.payload.upscale_model);
  const id=d.kind==="tts"?"tts:"+d.payload.drive_slot+":"+await digest(d.payload.text):d.kind==="read_page"?"read:"+d.payload.page_id+":"+d.payload.sha256:d.kind==="transcribe"?"speech:"+d.payload.sha256:d.kind.startsWith("colab_")?d.kind+":"+await digest(compact(identity)):crypto.randomUUID();
  const task=await db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,state,due,updated) VALUES(?,?,?,'queued',?,?)")
     .bind(id,d.kind,compact(d.payload),t,t).run();
  if(task.meta.changes)await event(db,id,"queued",{kind:d.kind});
  return json({id,reused:!task.meta.changes},task.meta.changes?202:200);
 }
 if(path==="/api/retry-media") {
  if(!ok(d.id,240))return json({error:"Invalid task"},400);
  const result=await db.prepare(`UPDATE task SET state='queued',attempts=0,updated=?,due=?,progress=0,result=NULL
     WHERE id=? AND state='review' AND kind IN ('render_legacy','assemble_legacy','render_written','assemble_written','colab_upscale','colab_download','colab_discover','publish_private')`).bind(t,t,d.id).run();
  if(!result.meta.changes)return json({error:"Only reviewed media tasks can be retried here"},409);
  await event(db,d.id,"operator_retry",{});
  return json({ok:true});
 }
 if(path==="/api/publish-local"&&env.DESKTOP) {
  if(!env.YOUTUBE)return json({error:"The desktop YouTube account is not configured"},409);
  if(!ok(d.id,240))return json({error:"Select a completed video"},400);
  const saved=await db.prepare("SELECT payload,result FROM task WHERE id=? AND state='done' AND kind IN ('assemble_legacy','assemble_written')")
    .bind(d.id).first();
  if(!saved)return json({error:"The selected final video has no verified receipt"},409);
  const scope=JSON.parse(saved.payload), output=JSON.parse(saved.result), id="publish:"+output.sha256;
  if(!hex(output.sha256)||!hostedSlot(scope.drive_slot))return json({error:"The export has an invalid Drive receipt"},409);
  const name=scope.title||(d.id.includes(':5263eb4241b5:')?'7th Time Loop':'Manga recap');
  await db.batch([
   db.prepare("INSERT OR IGNORE INTO task(id,kind,payload,state,due,updated) VALUES(?,'publish_private',?,'queued',?,?)")
     .bind(id,compact({drive_slot:scope.drive_slot,title:(name+" | "+scope.part).slice(0,100)}),t,t),
   db.prepare("INSERT OR IGNORE INTO dependency VALUES(?,?)").bind(id,d.id),
  ]);
  await event(db,id,"publication_queued",{});
  return json({id},202);
 }
 if(path==="/api/task-control"&&env.DESKTOP) {
  if(!ok(d.id,240)||!["hold","resume"].includes(d.action))return json({error:"Invalid task control"},400);
  const hold=d.action==="hold";
  const changed=await db.prepare(`UPDATE task SET state=?,updated=?,due=? WHERE id=? AND state=?
   AND kind NOT IN ('archive_catalog','archive_chapter')`)
   .bind(hold?"held":"queued",t,t,d.id,hold?"queued":"held").run();
  if(!changed.meta.changes)return json({error:"The task state changed. Refresh and try again."},409);
  await event(db,d.id,d.action,{});
  return json({ok:true});
 }
 if(path==="/api/project"&&env.DESKTOP) {
  if(!ok(d.id,240)||!["active","paused","archived"].includes(d.state))return json({error:"Invalid project control"},400);
  const project=await db.prepare("SELECT kind FROM task WHERE id=? AND kind IN ('archive_catalog','colab_discover')").bind(d.id).first();
  if(!project)return json({error:"Project was not found"},404);
  if(d.state!=="archived"){
   const cleanup=await db.prepare("SELECT json_extract(value,'$.state') AS state FROM control WHERE name='project_cleanup:'||?").bind(d.id).first();
   if(["trashing","trashed"].includes(cleanup?.state))return json({error:"Restore the project's media from Drive Trash before resuming it."},409);
  }
  if(d.state==="archived") {
   const current=await db.prepare("SELECT value FROM control WHERE name='project:'||?").bind(d.id).first();
   if(current?.value!=="paused")return json({error:"Pause the project before archiving it"},409);
  }
  const statements=[db.prepare("INSERT INTO control(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value")
   .bind("project:"+d.id,d.state)];
  if(d.state==="active") {
   statements.push(db.prepare("UPDATE task SET payload=json_set(payload,'$.production',json('true')) WHERE id=?").bind(d.id));
   statements.push(db.prepare(`UPDATE task SET state='queued',due=?,updated=?,lease=NULL,expires=NULL
    WHERE state='paused' AND id IN (SELECT task_id FROM project_task WHERE project=?)`).bind(t,t,d.id));
  }
  await db.batch(statements);
  return json({ok:true});
 }
 if(path==="/api/project-editorial"&&env.DESKTOP){
  if(!ok(d.id,240)||!d.editorial||!editorialSettings(d.editorial))return json({error:"Invalid video settings"},400);
  const r=await db.prepare("UPDATE task SET payload=json_set(payload,'$.editorial',json(?)),updated=? WHERE id=? AND kind IN ('archive_catalog','colab_discover')")
   .bind(compact(d.editorial),t,d.id).run();
  return r.meta.changes?json({ok:true}):json({error:"Project was not found"},404);
 }
 if(["/api/project-settings","/api/project-upscale"].includes(path)&&env.DESKTOP){
  const upscaleOnly=path==="/api/project-upscale";
  if(!ok(d.id,240)||(upscaleOnly&&typeof d.upscaling!=="boolean")||
     (d.upscaling!==undefined&&typeof d.upscaling!=="boolean")||
     (!upscaleOnly&&(!d.editorial||!editorialSettings(d.editorial)||!durationRange(d.part_minutes)||
     !d.release_mode||typeof d.cleanup_after_upload!=="boolean"||!releaseSettings(d))))
   return json({error:"Invalid project settings"},400);
  const project=await db.prepare("SELECT payload FROM task WHERE id=? AND kind IN ('archive_catalog','colab_discover')").bind(d.id).first();
  if(!project)return json({error:"Project was not found"},404);
  const prior=JSON.parse(project.payload);
  const locked=await db.prepare("SELECT 1 FROM control WHERE name=?").bind('retirement:'+d.id).first();
  const upscaleChanged=d.upscaling!==undefined&&d.upscaling!==Boolean(prior.upscale_profiles?.length);
  const sameMessages=upscaleOnly||(['intro','outro','credits','cta','intro_direction','outro_direction','cta_direction'].every(key=>(d.editorial[key]||'')===(prior.editorial?.[key]||''))&&
   ['recap','subscribe','include_outro'].every(key=>(d.editorial[key]??true)===(prior.editorial?.[key]??true))&&
   (d.editorial.card_style||'manga')===(prior.editorial?.card_style||'manga'));
  if(locked&&(upscaleChanged||(!upscaleOnly&&(d.release_mode!==(prior.release_mode||'parts_and_full')||compact(d.part_minutes)!==compact(prior.part_minutes||[45,60])||
     !sameMessages))))
   return json({error:"Only cleanup settings can change during finalization"},409);
  if(!upscaleOnly&&d.release_mode!== (prior.release_mode||'parts_and_full')){
   const upload=await db.prepare(`SELECT 1 FROM dependency dp JOIN task release ON release.id=dp.task_id
    JOIN task part ON part.id=dp.prerequisite WHERE release.kind='publish_private'
    AND json_extract(part.payload,'$.series')=? LIMIT 1`).bind(d.id).first();
   if(upload)return json({error:"Release format is locked after a part upload is queued"},409);
  }
  const spec=upscaleOnly?{...prior}:{...prior,part_minutes:d.part_minutes,editorial:d.editorial,
    release_mode:d.release_mode,cleanup_after_upload:d.cleanup_after_upload};
  if(upscaleChanged){
   const profiles=d.upscale_profiles||prior.download_profiles||[prior.colab_slot].filter(hostedSlot);
   if(d.upscaling&&(!profileList(profiles)||!profiles.length))return json({error:"Register a Colab account before enabling upscaling"},409);
   spec.upscale_profiles=d.upscaling?profiles:[];
   if(d.upscaling)spec.upscale_model=animeUpscale;
  }
  await db.batch([
   db.prepare("UPDATE task SET payload=?,updated=? WHERE id=?").bind(compact(spec),t,d.id),
   ...(!sameMessages?[db.prepare("UPDATE task SET state='archived',updated=? WHERE kind='write_editorial' AND json_extract(payload,'$.series')=? AND state IN ('queued','review')").bind(t,d.id)]:[]),
  ]);
  return json({ok:true});
 }
 if(path==="/api/stage") {
  if(!Array.isArray(d.kinds)||!d.kinds.length||d.kinds.length>10||d.kinds.some(kind=>!Object.hasOwn(valid,kind))||
     typeof d.paused!=="boolean")return json({error:"Invalid stage control"},400);
  await db.batch(d.kinds.map(kind=>db.prepare("INSERT INTO control(name,value) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET value=excluded.value")
    .bind("stage:"+kind,d.paused?"1":"0")));
  return json({ok:true});
 }
 if(path==="/api/archive-diagnostic") {
  if(!ok(d.id,240)||typeof d.archived!=="boolean")return json({error:"Invalid task"},400);
  const result=await db.prepare(`UPDATE task SET state=?,updated=? WHERE id=?
   AND kind IN ('probe','transcribe') AND state IN ('done','archived') AND state<>?
   AND NOT EXISTS(SELECT 1 FROM dependency WHERE prerequisite=task.id)`)
   .bind(d.archived?"archived":"done",t,d.id,d.archived?"archived":"done").run();
  if(!result.meta.changes)return json({error:"Only completed standalone diagnostics can be archived"},409);
  await event(db,d.id,d.archived?"archived":"restored",{});
  return json({ok:true});
 }
 if(path==="/api/pause") {
  if(typeof d.paused!=="boolean")return json({error:"Invalid pause request"},400);
  await db.batch([
   db.prepare("UPDATE control SET value=? WHERE name='paused'").bind(d.paused?"1":"0"),
   db.prepare("INSERT INTO event(task_id,action,at,detail) VALUES(NULL,?,?,?)").bind(d.paused?"paused":"resumed",t,"{}")
  ]);
  return json({paused:d.paused});
 }
 if(!worker)return json({error:"Unknown operator action"},404);
 if(path==="/worker/key-order") {
  if(!ok(d.model,150))return json({error:"Invalid model"},400);
  const rows=await db.prepare("SELECT credential,max(at) AS at FROM request_usage WHERE model=? GROUP BY credential")
    .bind(d.model).all();
  return json({last_used:rows.results});
 }
 if(path==="/worker/claim") {
  if(!slug(d.worker)||!Array.isArray(d.kinds)||!d.kinds.length||d.kinds.some(k=>!Object.hasOwn(valid,k)))return json({error:"Invalid worker capabilities"},400);
  const token=crypto.randomUUID(), marks=d.kinds.map(()=>"?").join(",");
  await db.prepare("UPDATE task SET state='review',updated=?,result=? WHERE state='running' AND expires<=? AND (attempts>=3 OR EXISTS(SELECT 1 FROM request_usage r WHERE r.task_id=task.id AND settled IS NULL))").bind(t,compact({error:"Lease expired repeatedly"}),t).run();
  if(d.kinds.some(kind=>["read_page","write_unit","tts"].includes(kind))) {
   // The provider may have accepted a request just before its worker stopped.
   // Preserve the reservation in the ledger and keep the original review time.
   await db.batch([
    db.prepare(`UPDATE task SET result=? WHERE ${unconfirmedGeneration}`)
      .bind(compact({reason:"Provider acceptance is unknown after the worker lease expired."})),
    db.prepare(`UPDATE request_usage SET status='unknown',settled=?
       WHERE settled IS NULL AND task_id IN (SELECT id FROM task WHERE state='review'
         AND kind IN ('read_page','write_unit','tts') AND json_extract(result,'$.reason')=?)`)
      .bind(t,"Provider acceptance is unknown after the worker lease expired."),
   ]);
   // An explicitly settled ambiguous generation gets one replay after cooling
   // down. Both attempts remain in the usage ledger.
   await db.prepare(`UPDATE task SET state='queued',attempts=0,due=?,updated=?,progress=0
    WHERE ${recoverableGeneration}`)
    .bind(t,t,t-600).run();
  }
  const row=await db.prepare(`UPDATE task SET state='running',worker=?,lease=?,expires=?,attempts=attempts+1,updated=?,progress=0
    WHERE id=(SELECT id FROM task WHERE ((state='queued' AND due<=?) OR (state='running' AND expires<=?))
              AND NOT EXISTS(SELECT 1 FROM dependency dep JOIN task needed ON needed.id=dep.prerequisite
                             WHERE dep.task_id=task.id AND needed.state!='done'
                               AND NOT (task.kind IN ('write_unit','render_written') AND needed.kind='read_page' AND needed.state='omitted')
          AND NOT (task.kind='write_unit' AND needed.kind='read_page' AND needed.state='review'
            AND needed.id NOT IN (SELECT value FROM json_each(task.payload,'$.readings'))
            AND EXISTS(SELECT 1 FROM event WHERE task_id=needed.id AND action='source_transfer_retry_v1')))
              AND (kind NOT LIKE 'colab_%' OR json_extract(payload,'$.colab_slot')=?)
              ${gpuAvailable}
              AND attempts<3 AND NOT EXISTS(SELECT 1 FROM control WHERE name IN ('paused','stage:'||task.kind) AND value='1') AND kind IN (${marks}) ${env.DESKTOP?projectGate:""} ORDER BY priority,due,id LIMIT 1) RETURNING id,kind,payload,lease,attempts`)
    .bind(d.worker,token,t+150,t,t,t,Number(d.profile)||0,...d.kinds).first();
  if(row){
   await event(db,row.id,"claimed",{worker:d.worker});
   if(["assemble_legacy","write_unit","render_written","assemble_written","publish_private"].includes(row.kind)){
    const fields=row.kind==="publish_private"?"p.id,p.result,p.payload":"p.id,p.result";
    const inputs=await db.prepare(`SELECT ${fields} FROM dependency d JOIN task p ON p.id=d.prerequisite WHERE d.task_id=?`).bind(row.id).all();
    row.inputs=inputs.results.map(p=>({id:p.id,...JSON.parse(p.result)}));
    if(row.kind==="write_unit"){
     const spec=JSON.parse(row.payload);
     if(Array.isArray(spec.context_readings)){
      const drafts=await db.prepare("SELECT id,result FROM task WHERE state='done' AND kind='write_unit' AND id IN (SELECT value FROM json_each(?))").bind(compact(spec.previous)).all();
      row.inputs.push(...drafts.results.map(p=>({id:p.id,...JSON.parse(p.result)})));
     }
    }
    if(row.kind==="publish_private"&&inputs.results.length) row.release=JSON.parse(inputs.results[0].payload);
   }
  }
  return json({task:row});
 }
 if(path==="/worker/resource") {
  if(!slug(d.id)||!["api","drive","colab"].includes(d.kind))return json({error:"Invalid resource"},400);
  await db.prepare(`INSERT INTO resource VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
      kind=excluded.kind,provider=excluded.provider,quota_group=excluded.quota_group,details=excluded.details,checked=excluded.checked`)
    .bind(d.id,d.kind,d.provider??null,d.quota_group??null,compact(d.details),t).run();
  return json({ok:true});
 }
 const owned=()=>db.prepare("SELECT 1 FROM task WHERE id=? AND lease=? AND state='running' AND expires>?").bind(d.id,d.lease,t).first();
 if(!ok(d.id,240)||!ok(d.lease))return json({error:"Missing lease"},400);
 if(path==="/worker/heartbeat") {
  const progress=Math.max(0,Math.min(99,Number.isInteger(d.progress)?d.progress:0));
  const row=await db.prepare("UPDATE task SET expires=?,updated=?,progress=max(progress,?) WHERE id=? AND lease=? AND state='running' AND expires>?")
   .bind(t+150,t,progress,d.id,d.lease,t).run();
  return json({ok:!!row.meta.changes},row.meta.changes?200:409);
 }
 if(path==="/worker/finish") {
  if(!["done","review","omitted","deferred"].includes(d.state))return json({error:"Invalid state"},400);
  const state=d.state==="deferred"?"queued":d.state;
  const delay=d.state==="deferred"?Math.min(86400,Math.max(60,Number(d.delay)||900)):0;
  const prior=await db.prepare("SELECT 1 FROM task WHERE id=? AND lease=? AND state=? AND state<>'running' AND result=?")
   .bind(d.id,d.lease,state,compact(d.result)).first();
  if(prior)return json({ok:true,reused:true});
  const statements=[];
  if(state==="done" && Array.isArray(d.result?.chapters) && d.result.chapters.length>0 && d.result.chapters.length<=1000 &&
     d.result.chapters.every(ch=>chapterURL(ch.url)&&ok(ch.name,150))) {
   const parent=await db.prepare("SELECT payload FROM task WHERE id=? AND lease=? AND state='running' AND expires>? AND kind='colab_discover'")
     .bind(d.id,d.lease,t).first();
   if(parent) {
    const spec=JSON.parse(parent.payload);
    const profiles=spec.download_profiles||[spec.colab_slot];
    const chapters=await Promise.all(d.result.chapters.map(async (ch,index)=>{
     return {id:"colab_download:"+await digest(compact([ch.url,spec.drive_slot])), chapter_url:ch.url,
       colab_slot:profiles[index%profiles.length]};
    }));
    statements.push(db.prepare(`INSERT OR IGNORE INTO task(id,kind,payload,state,due,updated,priority)
      SELECT json_extract(value,'$.id'),'colab_download',json_object('url',?,'chapter_url',json_extract(value,'$.chapter_url'),
             'colab_slot',json_extract(value,'$.colab_slot'),'download_profiles',json(?),
             'drive_slot',CAST(? AS INTEGER)),'queued',?,?,10+CAST(key AS INTEGER)
      FROM json_each(?) WHERE EXISTS(SELECT 1 FROM task WHERE id=? AND lease=? AND state='running' AND expires>?)`)
      .bind(spec.url,compact(profiles),spec.drive_slot,t,t,compact(chapters),d.id,d.lease,t));
   }
  }
  // Chapter commit and page jobs share a transaction. A stale lease cannot enqueue children.
  if(state==="done" && d.result?.chapter_url && Array.isArray(d.result.artifacts) && d.result.artifacts.length<=500) {
   const parent=await db.prepare("SELECT payload FROM task WHERE id=? AND lease=? AND state='running' AND expires>? AND kind='colab_download'")
     .bind(d.id,d.lease,t).first();
   if(parent && d.result.artifacts.every(artifact=>hex(artifact.sha256))) {
    const spec=JSON.parse(parent.payload);
    const chapterKey=(await digest(spec.chapter_url)).slice(0,24);
    statements.push(db.prepare(`INSERT OR IGNORE INTO task(id,kind,payload,state,due,updated)
      SELECT 'read:'||page||':'||sha,'read_page',json_object('page_id',page,'sha256',sha,'archive','vnext','drive_slot',CAST(? AS INTEGER)),'queued',?,?
        FROM (SELECT ?||'-p'||printf('%03d',CAST(key AS INTEGER)+1) AS page,json_extract(value,'$.sha256') AS sha FROM json_each(?))
       WHERE EXISTS(SELECT 1 FROM task WHERE id=? AND lease=? AND state='running' AND expires>?)`)
       .bind(spec.drive_slot,t,t,chapterKey,compact(d.result.artifacts),d.id,d.lease,t));
   }
  }
  if(state==="queued" && [600,1800,3600].includes(d.result?.gpu_cooldown)){
   statements.push(db.prepare(`INSERT INTO control(name,value)
      SELECT 'colab-gpu:'||json_extract(payload,'$.colab_slot'),CAST(? AS TEXT) FROM task
      WHERE id=? AND lease=? AND state='running' AND expires>? AND kind='colab_upscale'
      ON CONFLICT(name) DO UPDATE SET value=CAST(max(CAST(control.value AS INTEGER),CAST(excluded.value AS INTEGER)) AS TEXT)`)
    .bind(t+d.result.gpu_cooldown,d.id,d.lease,t));
  }
  if(state==="queued" && d.result?.rotate_colab===true){
   const parent=await db.prepare("SELECT payload FROM task WHERE id=? AND lease=? AND state='running' AND expires>? AND kind IN ('colab_download','colab_discover','colab_upscale')")
     .bind(d.id,d.lease,t).first();
   if(parent){
    const spec=JSON.parse(parent.payload);
    const profiles=spec.upscale_profiles||spec.download_profiles||[spec.colab_slot];
    const attempted=[...new Set([...(spec.failed_colab_slots||[]),spec.colab_slot])];
    const next=profiles.find(slot=>!attempted.includes(slot));
    if(profileList(profiles)){
     spec.failed_colab_slots=next?attempted:[];
     if(next)spec.colab_slot=next;
     statements.push(db.prepare("UPDATE task SET payload=? WHERE id=? AND lease=? AND state='running' AND expires>?")
       .bind(compact(spec),d.id,d.lease,t));
    }
   }
  }
  if(d.state==="deferred" && d.result?.reason==="Narration warm-up could not be verified; retrying with direct Charon speech.") {
   statements.push(db.prepare(`UPDATE task SET payload=json_set(payload,'$.direct_speech',json('true'))
      WHERE id=? AND lease=? AND state='running' AND expires>? AND kind='tts'`).bind(d.id,d.lease,t));
  }
  if(d.state==="deferred" && d.result?.reason==="Direct Charon speech failed audio validation; retrying.") {
   statements.push(db.prepare(`UPDATE task SET payload=json_set(payload,'$.direct_validation_retries',
       coalesce(json_extract(payload,'$.direct_validation_retries'),0)+1)
      WHERE id=? AND lease=? AND state='running' AND expires>? AND kind='tts'`).bind(d.id,d.lease,t));
  }
  statements.push(db.prepare(`INSERT INTO event(task_id,action,at,detail)
    SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM task WHERE id=? AND lease=? AND state='running' AND expires>?)`)
   .bind(d.id,d.state,t,d.result?.reason?compact({reason:d.result.reason}):"{}",d.id,d.lease,t));
  statements.push(db.prepare(`UPDATE task SET state=?,result=?,updated=?,due=?,
       attempts=CASE WHEN ?='queued' THEN attempts-1 ELSE attempts END,
       progress=CASE WHEN ?='done' THEN 100 ELSE progress END WHERE id=? AND lease=? AND state='running' AND expires>?`)
   .bind(state,compact(d.result),t,t+delay,state,state,d.id,d.lease,t));
  const changed=(await db.batch(statements)).at(-1);
  if(!changed.meta.changes)return json({error:"Stale lease"},409);
  return json({ok:true});
 }
 if(path==="/worker/reserve") {
  if(!await owned())return json({error:"Stale lease"},409);
  if(![d.credential,d.quota_group,d.quota_day].every(slug)||!ok(d.model,150)||!/^[\w.:-]+(?:\/[\w.:-]+)?$/.test(d.model)||
     ![d.rpm,d.rpd].every(n=>Number.isInteger(n)&&n>0&&n<=1000))return json({error:"Invalid quota policy"},400);
  const id=crypto.randomUUID();
  const independent=d.quota_group==="google-key-"+d.credential;
  const accountColumn=independent?"credential":"quota_group";
  const account=independent?d.credential:d.quota_group;
  const row=await db.prepare(`INSERT INTO request_usage(id,task_id,credential,quota_group,model,quota_day,at)
    SELECT ?,?,?,?,?,?,? WHERE (SELECT count(*) FROM request_usage WHERE ${accountColumn}=? AND model=? AND quota_day=?)<?
    AND (SELECT count(*) FROM request_usage WHERE ${accountColumn}=? AND model=? AND at>?)<?
    AND NOT EXISTS(SELECT 1 FROM quota_hold WHERE model=?
       AND (scope=? OR (scope='*' AND ?=0)) AND until>?)
    AND NOT EXISTS(SELECT 1 FROM credential_hold WHERE credential=? AND model=? AND until>?)
    AND EXISTS(SELECT 1 FROM task WHERE id=? AND lease=? AND state='running' AND expires>?) RETURNING id`)
   .bind(id,d.id,d.credential,d.quota_group,d.model,d.quota_day,t,account,d.model,d.quota_day,d.rpd,account,d.model,t-60,d.rpm,d.model,d.quota_group,Number(independent),t,d.credential,d.model,t,d.id,d.lease,t).first();
  return json({reserved:row?.id??null});
 }
 if(path==="/worker/settle") {
  if(!await owned())return json({error:"Stale lease"},409);
  if(!slug(d.status)||!slug(d.reservation))return json({error:"Invalid usage receipt"},400);
  const previous = await db.prepare("SELECT model,quota_group,credential FROM request_usage WHERE id=? AND task_id=? AND settled IS NULL").bind(d.reservation,d.id).first();
  if(!previous)return json({ok:true});
  const statements=[db.prepare("UPDATE request_usage SET status=?,input_tokens=?,output_tokens=?,elapsed_ms=?,settled=? WHERE id=? AND task_id=? AND settled IS NULL")
   .bind(d.status,d.input_tokens??null,d.output_tokens??null,d.elapsed_ms??null,t,d.reservation,d.id)];
  if(d.status==="429") {
   const seconds=Math.min(86400,Math.max(60,Number(d.retry_seconds)||120));
   statements.push(db.prepare("INSERT INTO quota_hold VALUES(?,?,?) ON CONFLICT(scope,model) DO UPDATE SET until=max(quota_hold.until,excluded.until)")
      .bind(previous.quota_group,previous.model,t+seconds));
  } else if(["401","403","500","502","503","504"].includes(d.status)) {
   const seconds=["401","403"].includes(d.status)?900:Math.min(86400,Math.max(60,Number(d.retry_seconds)||120));
   statements.push(db.prepare("INSERT INTO credential_hold VALUES(?,?,?) ON CONFLICT(credential,model) DO UPDATE SET until=max(credential_hold.until,excluded.until)")
      .bind(previous.credential,previous.model,t+seconds));
  }
  await db.batch(statements);
  return json({ok:true});
 }
 return json({error:"Unknown worker action"},404);
}

export default {async fetch(req,env,ctx) {
 try{return await handle(req,env,ctx);}
 catch(error){
  if(/(?:7500|daily row|row reads?.{0,90}limit)/i.test(String(error))){
   const remaining=86400-(now()%86400);
   return Response.json({error:"Cloud database daily read limit reached. Saved work will be available after the reset.",retry_at:now()+remaining},
                        {status:503,headers:{"Cache-Control":"no-store","Retry-After":String(remaining)}});
  }
  console.error("Studio request failed",new URL(req.url).pathname,String(error).slice(0,350));
  return json({error:"A cloud database operation failed."},500);
 }
}};
