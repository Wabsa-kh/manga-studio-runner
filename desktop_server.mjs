import {createServer} from "node:http";
import {readFileSync} from "node:fs";
import {dirname,join} from "node:path";
import {registerHooks} from "node:module";
import {fileURLToPath} from "node:url";
import {DatabaseSync} from "node:sqlite";
import {execFile} from "node:child_process";
import {timingSafeEqual} from "node:crypto";
import {promisify} from "node:util";

const dashboard = new URL("./cloud/dashboard.html", import.meta.url);
registerHooks({
  load(url, context, nextLoad) {
    if (url === dashboard.href) {
      return {format:"module", source:"export default "+JSON.stringify(readFileSync(dashboard, "utf8")), shortCircuit:true};
    }
    return nextLoad(url, context);
  }
});

const {default: worker} = await import("./cloud/worker.mjs");
const database = new DatabaseSync(process.env.STUDIO_LOCAL_DB);
database.exec("PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;");
database.exec(readFileSync(new URL("./cloud/schema.sql", import.meta.url), "utf8"));
const port = Number(process.env.STUDIO_LOCAL_PORT || 8767);
const localHost = "127.0.0.1:" + port;
const origin = "http://" + localHost;
const remoteConfig=join(dirname(process.env.STUDIO_LOCAL_DB),"remote.json");
function trustedOrigin(headers){
  if(headers.host===localHost&&!headers["x-forwarded-host"])return origin;
  if(headers["x-forwarded-proto"]!=="https")return null;
  let policy;
  try{policy=JSON.parse(readFileSync(remoteConfig,"utf8"));}
  catch{return null;}
  const {host,login}=policy;
  if(typeof login!=="string"||!login||headers["tailscale-user-login"]!==login)return null;
  if(typeof host!=="string"||!/^[a-z0-9][a-z0-9.-]*\.ts\.net:8443$/.test(host))return null;
  const forwarded=headers["x-forwarded-host"]||headers.host;
  return forwarded===host?"https://"+host:null;
}

class Statement {
  constructor(sql, args=[]) { this.sql=sql; this.args=args; }
  bind(...args) { return new Statement(this.sql,args); }
  first() { return database.prepare(this.sql).get(...this.args) ?? null; }
  all() { return {results:database.prepare(this.sql).all(...this.args)}; }
  run() {
    const info=database.prepare(this.sql).run(...this.args);
    return {meta:{changes:Number(info.changes),last_row_id:Number(info.lastInsertRowid)}};
  }
  batchItem() { return /^\s*(?:SELECT|WITH|EXPLAIN)\b/i.test(this.sql) ? this.all() : this.run(); }
}

const db = {
  prepare: sql => new Statement(sql),
  batch(statements) {
    database.exec("BEGIN IMMEDIATE");
    try {
      const output=statements.map(statement=>statement.batchItem());
      database.exec("COMMIT");
      return output;
    } catch(error) {
      database.exec("ROLLBACK");
      throw error;
    }
  }
};

const reportOnly=process.env.STUDIO_REPORT_ONLY==="1";
const runFile=promisify(execFile);
const hostedControls=new Set(["pause","stage","project","project-editorial","project-settings","project-upscale","cleanup-project","retire-project","task-control","retry-media","queue","run","connect-account"]);
const hostedRepo="Wabsa-kh/manga-studio-runner";
const projectRoot=dirname(fileURLToPath(import.meta.url));
let dispatching=false;
let dispatchBackoffUntil=0;
let runsCache, runsRequest;
let accountsCache,accountsRequest;

function hostedResponse(body,status=200){
  return Response.json(body,{status,headers:{"Cache-Control":"no-store"}});
}
function authorizedOperator(request){
  const expected=Buffer.from("Basic "+Buffer.from("operator:"+env.OPERATOR_PASSWORD).toString("base64"));
  const actual=Buffer.from(request.headers.get("Authorization") || "");
  return actual.length===expected.length && timingSafeEqual(actual,expected);
}
async function hostedRuns(request){
  if(!authorizedOperator(request))return hostedResponse({error:"Sign in again."},401);
  if(runsCache && Date.now()-runsCache.checked<60000)return hostedResponse(runsCache);
  runsRequest??=(async()=>{
    try{
      const {stdout}=await runFile("gh",["run","list","--repo",hostedRepo,"--workflow","daily-production.yml",
        "--limit","6","--json","number,databaseId,status,conclusion,url,updatedAt"],{timeout:10000,windowsHide:true});
      const runs=JSON.parse(stdout);
      let active=runs.find(run=>run.status==="in_progress");
      if(!active){
        const running=await runFile("gh",["run","list","--repo",hostedRepo,"--workflow","daily-production.yml",
          "--status","in_progress","--limit","1","--json","number,databaseId,status,conclusion,url,updatedAt"],
          {timeout:10000,windowsHide:true});
        active=JSON.parse(running.stdout)[0];
        if(active)runs.unshift(active);
      }
      if(active){
        try{
          const detail=await runFile("gh",["run","view",String(active.databaseId),"--repo",hostedRepo,"--json","jobs"],{timeout:8000,windowsHide:true});
          active.step=JSON.parse(detail.stdout).jobs.flatMap(job=>job.steps??[]).find(step=>step.status==="in_progress")?.name;
        }catch{/* The run link remains available while GitHub loads its steps. */}
      }
      return runsCache={checked:Date.now(),runs};
    }catch{
      return runsCache={checked:Date.now(),runs:runsCache?.runs??[],error:"GitHub status is temporarily unavailable."};
    }
  })().finally(()=>{runsRequest=undefined;});
  return hostedResponse(await runsRequest);
}
async function hostedAccounts(request){
  if(!authorizedOperator(request))return hostedResponse({error:"Sign in again."},401);
  if(accountsCache&&Date.now()-accountsCache.checked<300000)return hostedResponse(accountsCache);
  accountsRequest??=(async()=>{
    try {
      const [secrets,variables]=await Promise.all(["secret","variable"].map(type=>runFile("gh",
        [type,"list","--repo",hostedRepo,"--json","name"],{timeout:10000,windowsHide:true})));
      const secretNames=new Set(JSON.parse(secrets.stdout).map(row=>row.name));
      const variableNames=new Set(JSON.parse(variables.stdout).map(row=>row.name));
      const slots=Array.from({length:7},(_,i)=>i+2).map(slot=>({
        slot,colab:secretNames.has("COLAB_ADC_JSON_"+slot),
        drive:secretNames.has("MANGA_RCLONE_CONFIG_"+slot)&&variableNames.has("MANGA_DRIVE_REMOTE_"+slot)
      }));
      return accountsCache={checked:Date.now(),slots};
    }catch{
      return {slots:accountsCache?.slots??[],error:"Could not check GitHub account slots."};
    }
  })().finally(()=>{accountsRequest=undefined;});
  return hostedResponse(await accountsRequest);
}
async function dispatchHosted(request, requestOrigin) {
  const respond=hostedResponse;
  if(!authorizedOperator(request))return respond({error:"Sign in again."},401);
  if(requestOrigin!==origin || request.headers.get("Origin")!==origin || request.headers.get("X-Studio-Control")!=="1"){
    return respond({error:"Open the local dashboard to change the hosted queue."},403);
  }
  let command;
  try{command=await request.json();}catch{return respond({error:"Invalid queue command."},400);}
  if(!hostedControls.has(command?.action) || !command.payload || typeof command.payload!=="object" ||
     JSON.stringify(command).length>4096 || (command.action==="queue" && command.payload.kind!=="colab_discover")){
    return respond({error:"Invalid queue command."},400);
  }
  if(command.action==="connect-account"){
    if(process.platform!=="win32")return respond({error:"Open connect_account.py on this computer."},400);
    try{
      await runFile("powershell.exe",["-NoProfile","-NonInteractive","-Command",
        "Start-Process -FilePath '.\\Connect Production Account.cmd'"],
        {cwd:projectRoot,timeout:10000,windowsHide:true});
      return respond({ok:true,local:true},202);
    }catch{return respond({error:"Could not start the account setup window."},502);}
  }
  if(dispatching||Date.now()<dispatchBackoffUntil)return respond({error:"A command was just sent. Wait for GitHub to show it in the run list."},409);
  dispatching=true;
  try{
    const repo=hostedRepo;
    const pending=await Promise.all(["pending","queued","waiting","requested"].map(status=>
      runFile("gh",["run","list","--repo",repo,"--workflow","daily-production.yml","--status",status,
        "--limit","1","--json","url"],{timeout:10000,windowsHide:true})));
    if(pending.some(result=>JSON.parse(result.stdout).length))
      return respond({error:"A production run is already waiting. Wait for it to start before sending another command."},409);
    const args=["workflow","run","daily-production.yml","--repo",repo,"--ref","main"];
    if(command.action!=="run")args.push("-f","control_only=true","-f","queue_command="+JSON.stringify(command));
    const {stdout}=await runFile("gh",args,{timeout:20000,windowsHide:true});
    dispatchBackoffUntil=Date.now()+20000;
    runsCache=undefined;
    const run=stdout.match(/https:\/\/github\.com\/Wabsa-kh\/manga-studio-runner\/actions\/runs\/\d+/i)?.[0];
    return respond({ok:true,run},202);
  }catch{
    return respond({error:"GitHub did not confirm the request. Check the Actions list and the local GitHub sign-in."},502);
  }finally{dispatching=false;}
}
function hostedStorage(request){
  if(!authorizedOperator(request))return hostedResponse({error:"Sign in again."},401);
  let audit=null;
  try{audit=JSON.parse(db.prepare("SELECT value FROM control WHERE name='storage_audit'").get()?.value||"null");}
  catch{}
  try{
    const path=join(dirname(dirname(process.env.STUDIO_LOCAL_DB)),"drive1-cleanup-plan.json");
    const {bytes,counts,state,created_utc}=JSON.parse(readFileSync(path,"utf8"));
    return hostedResponse({bytes,counts,state,created_utc,audit});
  }catch{return hostedResponse({state:"unavailable",audit});}
}
function desktopHealth(){
  if(reportOnly){
    let fetched=null;
    try{fetched=JSON.parse(readFileSync(join(dirname(process.env.STUDIO_LOCAL_DB),"report-state.json"),"utf8")).fetched_utc;}
    catch{}
    return {report_only:true, fetched_utc:fetched};
  }
  let checkpoint=null;
  try{checkpoint=JSON.parse(readFileSync(join(dirname(process.env.STUDIO_LOCAL_DB),"drive-backup.json"),"utf8")).verified_utc;}
  catch{}
  return {drive_checkpoint:checkpoint};
}

const env = {DB:db, DESKTOP:true, REPORT_ONLY:reportOnly, YOUTUBE:process.env.STUDIO_YOUTUBE_READY==="True", desktopHealth, OPERATOR_PASSWORD:process.env.STUDIO_OPERATOR_PASSWORD, WORKER_TOKEN:process.env.STUDIO_WORKER_TOKEN};
if(!env.OPERATOR_PASSWORD || !env.WORKER_TOKEN) throw new Error("Missing desktop credentials.");
const server = createServer(async (incoming,outgoing) => {
  const requestOrigin=trustedOrigin(incoming.headers);
  if(!requestOrigin){
    outgoing.writeHead(403).end();
    return;
  }
  try {
    let size=0;
    const chunks=[];
    for await (const chunk of incoming) {
      size+=chunk.length;
      if(size>512000){outgoing.writeHead(413).end();return;}
      chunks.push(chunk);
    }
    const path=new URL(incoming.url,requestOrigin).pathname;
    const dispatch=reportOnly&&incoming.method==="POST"&&path==="/api/hosted-control";
    const getRuns=reportOnly&&incoming.method==="GET"&&path==="/api/hosted-runs";
    const getAccounts=reportOnly&&incoming.method==="GET"&&path==="/api/hosted-accounts";
    const getStorage=reportOnly&&incoming.method==="GET"&&path==="/api/hosted-storage";
    if(reportOnly && !dispatch && (incoming.method!=="GET" || path.startsWith("/worker/"))){
      outgoing.writeHead(405,{"Content-Type":"application/json","Cache-Control":"no-store"});
      outgoing.end(JSON.stringify({error:"This viewer is read-only. GitHub owns production."}));
      return;
    }
    const request=new Request(requestOrigin+incoming.url,{
      method:incoming.method,headers:incoming.headers,
      body:chunks.length ? Buffer.concat(chunks) : undefined,
    });
    if(requestOrigin!==origin&&new URL(request.url).pathname.startsWith("/worker/")){
      outgoing.writeHead(403).end();return;
    }
    const response=dispatch?await dispatchHosted(request,requestOrigin):
      getRuns?await hostedRuns(request):getAccounts?await hostedAccounts(request):
      getStorage?hostedStorage(request):await worker.fetch(request,env,{waitUntil(){}});
    outgoing.writeHead(response.status,Object.fromEntries(response.headers));
    outgoing.end(Buffer.from(await response.arrayBuffer()));
  } catch(error) {
    console.error("Desktop request failed:",error.name);
    if(!outgoing.headersSent)outgoing.writeHead(500);
    outgoing.end();
  }
});
server.listen(port,"127.0.0.1",()=>console.log("Studio ready at "+origin));
const owner=Number(process.env.STUDIO_OWNER_PID);
if(Number.isInteger(owner)&&owner>0){
  setInterval(()=>{
    try{process.kill(owner,0);}
    catch(error){if(error.code==="ESRCH")server.close(()=>process.exit(0));}
  },10000).unref();
}
