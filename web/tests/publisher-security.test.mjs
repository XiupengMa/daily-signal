import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {readFileSync} from 'node:fs';
import {registerHooks} from 'node:module';
import {beforeEach, describe, test} from 'node:test';
import {createHash} from 'node:crypto';
import {publisherAuthorized, sameOriginWrite, readLimitedJson} from '../lib/publisher-auth.ts';

const token = 'test-publisher-credential-not-a-real-secret-0123456789';
const hash = Buffer.from(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(token))).toString('hex');
const origin = 'https://example.test';
const authorizedHeaders = {'authorization': 'Bearer '+token};

test('publisher authorization fails closed and ignores spoofed platform identity', async () => {
  for (const envHash of [undefined, '', 'invalid', hash]) {
    assert.equal(await publisherAuthorized(new Request(origin,{headers:{'oai-authenticated-user-id':'owner','OAI-Sites-Authorization':'Bearer '+token}}),envHash),false);
  }
  for (const authorization of ['', 'Bearer wrong-token-012345678901234567890123456789', 'Basic '+token, 'Bearer '+token+' extra']) {
    assert.equal(await publisherAuthorized(new Request(origin,{headers:{'authorization':authorization}}),hash),false);
  }
  assert.equal(await publisherAuthorized(new Request(origin,{headers:authorizedHeaders}),hash),true);
  assert.equal(await publisherAuthorized(new Request(origin,{headers:authorizedHeaders}),undefined),false);
});

test('origin checks are defense in depth, not publisher authentication', () => {
  assert.equal(sameOriginWrite(new Request(origin)),true);
  assert.equal(sameOriginWrite(new Request(origin,{headers:{origin}})),true);
  assert.equal(sameOriginWrite(new Request(origin,{headers:{origin:'https://attacker.test'}})),false);
  assert.equal(sameOriginWrite(new Request(origin,{headers:{'sec-fetch-site':'cross-site'}})),false);
});

test('JSON is bounded by actual UTF-8 bytes including streamed bodies', async () => {
  assert.deepEqual(await readLimitedJson(new Request(origin,{method:'POST',body:'{"a":1}'}),7),{a:1});
  await assert.rejects(readLimitedJson(new Request(origin,{method:'POST',body:'{"a":"中"}'}),10),RangeError);
  await assert.rejects(readLimitedJson(new Request(origin,{method:'POST',body:'{}',headers:{'content-length':'100'}}),5),RangeError);
  let canceled=false;
  const stream=new ReadableStream({pull(controller){controller.enqueue(new Uint8Array(6));},cancel(){canceled=true;}});
  await assert.rejects(readLimitedJson(new Request(origin,{method:'POST',body:stream,duplex:'half'}),10),RangeError);
  assert.equal(canceled,true);
});

const records=new Map();
let reads=0,writes=0;
globalThis.__publisherTestEnv={RUNNER_TOKEN_SHA256:hash,BUCKET:{
 async head(){reads++;return {};},
 async get(key){reads++;const value=records.get(key);return value?{etag:'test',json:async()=>JSON.parse(value)}:null;},
 async put(key,body,options){if(options?.onlyIf instanceof Headers && options.onlyIf.get('If-None-Match')==='*' && records.has(key))return null;writes++;const data=typeof body==='string'?body:await new Response(body).text();records.set(key,data);return {size:Buffer.byteLength(data),etag:'test'};},
 async list(){reads++;return {objects:[{key:'editions/2026-01-02.json'},{key:'editions/private-notes.json'}],truncated:false};}
}};
registerHooks({resolve(specifier,context,nextResolve){
 if(specifier==='cloudflare:workers')return {url:'data:text/javascript,export const env=globalThis.__publisherTestEnv',shortCircuit:true};
 if(specifier.startsWith('@/'))return {url:new URL('../'+specifier.slice(2)+(specifier.endsWith('.json')?'':'.ts'),import.meta.url).href,shortCircuit:true};
 if(specifier==='./publisher-auth')return {url:new URL('../lib/publisher-auth.ts',import.meta.url).href,shortCircuit:true};
 return nextResolve(specifier,context);
},load(url,context,nextLoad){
 if(url.endsWith('/examples/edition.json'))return {format:'module',source:'export default '+readFileSync(new URL(url),'utf8'),shortCircuit:true};
 return nextLoad(url,context);
}});
const {POST}=await import('../app/api/update/route.ts');
const {PUT}=await import('../app/api/upload/route.ts');
const {GET:editions}=await import('../app/api/editions/route.ts');
const {editionSchema}=await import('../lib/edition.ts');

test('source URLs reject credentials, signed private links and local destinations',async()=>{
 const edition=JSON.parse(await readFile(new URL('../examples/edition.json',import.meta.url),'utf8'));
 for(const url of ['not-a-url','javascript:alert(1)','https://user:password@example.com/','https://example.com/?access_token=private','https://bucket.s3.amazonaws.com/a?X-Amz-Signature=private','https://files.oaiusercontent.com/a','https://localhost/private','https://127.0.0.1/private','https://[::1]/private']){
  const candidate=structuredClone(edition);candidate.items[0].sources[0].url=url;
  assert.equal(editionSchema.safeParse(candidate).success,false,url);
 }
 const candidate=structuredClone(edition);candidate.privateMetadata='not for publishing';
 assert.equal('privateMetadata' in editionSchema.parse(candidate),false);
});

test('unauthenticated and forged writes return 401 before accessing storage', async () => {
  const before=[reads,writes];
  for(const handler of [POST,PUT])for(const headers of [{},{origin},{...authorizedHeaders,'authorization':'Bearer invalid'},{'oai-authenticated-user-id':'owner'}]){
    const response=await handler(new Request(origin+'/api/update',{method:handler===POST?'POST':'PUT',headers,body:'{}'}));
    assert.equal(response.status,401);
  }
  assert.deepEqual([reads,writes],before);
});

test('authenticated cross-origin writes remain rejected', async () => {
  const response=await POST(new Request(origin+'/api/update',{method:'POST',headers:{...authorizedHeaders,origin:'https://attacker.test'},body:'{}'}));
  assert.equal(response.status,403);
});


test('authorized update validates, persists and reads back the exact news edition', async () => {
  const edition=JSON.parse(await readFile(new URL('../examples/edition.json',import.meta.url),'utf8'));
  const response=await POST(new Request(origin+'/api/update',{method:'POST',headers:{...authorizedHeaders,'content-type':'application/json'},body:JSON.stringify(edition)}));
  assert.equal(response.status,200);
  assert.deepEqual((await response.json()).saved,edition);
  assert.deepEqual(await (await editions(new Request(origin+'/api/editions?date='+edition.date))).json(),edition);
  assert.deepEqual(await (await editions(new Request(origin+'/api/editions'))).json(),{dates:['2026-01-02']});
});

test('authorized uploads require exact bounded size and allowed media keys', async () => {
  for(const length of ['', '-1', '1.5', 'NaN','104857601']){
    assert.equal((await PUT(new Request(origin+'/api/upload?key=2026-01-02/en.mp3',{method:'PUT',headers:{...authorizedHeaders,'content-length':length},body:'abc'}))).status,413);
  }
  const response=await PUT(new Request(origin+'/api/upload?key=2026-01-02/en.mp3',{method:'PUT',headers:{...authorizedHeaders,'content-length':'3'},body:'abc'}));
  assert.equal(response.status,200);
  assert.equal((await response.json()).size,3);
});

const {POST:claimJob,PATCH:updateJob}=await import('../app/api/jobs/route.ts');
test('daily job claim is exclusive, authenticated, and bound to run owner',async()=>{
 const date=new Intl.DateTimeFormat('en-CA',{timeZone:'America/Los_Angeles',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
 const request=(method,payload,auth=true)=>new Request(origin+'/api/jobs',{method,headers:auth?authorizedHeaders:{},body:JSON.stringify(payload)});
 assert.equal((await claimJob(request('POST',{date,runId:'one'},false))).status,401);
 assert.equal((await claimJob(request('POST',{date,runId:'one'}))).status,201);
 assert.equal((await claimJob(request('POST',{date,runId:'two'}))).status,409);
 assert.equal((await updateJob(request('PATCH',{date,runId:'two',state:'rendering',apiUsd:0,message:''}))).status,409);
 assert.equal((await updateJob(request('PATCH',{date,runId:'one',state:'published',apiUsd:1,message:''}))).status,200);
 assert.equal((await updateJob(request('PATCH',{date,runId:'one',state:'failed',apiUsd:1,message:''}))).status,409);
});

test('explicit recovery carries prior cost and cannot resume an active or completed job',async()=>{
 const date=new Intl.DateTimeFormat('en-CA',{timeZone:'America/Los_Angeles',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
 records.set('jobs/'+date+'.json',JSON.stringify({date,runId:'failed-1',state:'failed',apiUsd:1.75}));
 const req=(method,data)=>new Request(origin+'/api/jobs',{method,headers:authorizedHeaders,body:JSON.stringify(data)});
 assert.equal((await claimJob(req('POST',{date,runId:'new',resumeOf:'wrong'}))).status,409);
 const accepted=await claimJob(req('POST',{date,runId:'new',resumeOf:'failed-1'}));
 assert.equal(accepted.status,201);assert.equal((await accepted.json()).priorApiUsd,1.75);
 assert.equal((await claimJob(req('POST',{date,runId:'other',resumeOf:'new'}))).status,409);
 assert.equal((await updateJob(req('PATCH',{date,runId:'new',state:'failed',apiUsd:0,message:''}))).status,409);
});

const {GET:getJob}=await import('../app/api/jobs/route.ts');
const {GET:getCheckpoint,PUT:putCheckpoint}=await import('../app/api/checkpoints/route.ts');
const today = new Intl.DateTimeFormat('en-CA', {
  timeZone:'America/Los_Angeles', year:'numeric', month:'2-digit', day:'2-digit',
}).format(new Date());
const checksum = value => createHash('sha256').update(value).digest('hex');

// Use real version checks here so two requests reading the same snapshot cannot both win.
function versionedStorage() {
  const objects = new Map();
  let version = 0;
  return {
    async get(key) {return objects.get(key) ?? null;},
    async head(key) {return objects.get(key) ?? null;},
    async put(key, body, options = {}) {
      const value = typeof body === 'string' ? body : await new Response(body).text();
      const old = objects.get(key);
      if (options.onlyIf instanceof Headers && options.onlyIf.get('If-None-Match') === '*' && old) return null;
      if (options.onlyIf?.etagMatches && options.onlyIf.etagMatches !== old?.etag) return null;
      if (options.sha256 && checksum(value) !== options.sha256) throw Error('checksum mismatch');
      const item = {key, etag:String(++version), size:Buffer.byteLength(value), customMetadata:options.customMetadata,
        json:async () => JSON.parse(value), text:async () => value};
      objects.set(key,item);
      return item;
    },
    async list({prefix}) {return {objects:[...objects.values()].filter(item => item.key.startsWith(prefix)),truncated:false};},
    async delete(keys) {for (const key of keys) objects.delete(key);},
  };
}

function api(path, method, data, headers = {}) {
  return new Request(origin+'/api/'+path, {
    method, headers:{...authorizedHeaders, 'content-type':'application/json', ...headers},
    body:data === undefined ? undefined : JSON.stringify(data),
  });
}
const claim = (runId, options = {}) => claimJob(api('jobs','POST',{date:today,runId,durable:true,...options}));
const status = (runId,state,apiUsd,options = {}) => updateJob(api('jobs','PATCH',{date:today,runId,state,apiUsd,message:'',...options}));
const readJob = async () => (await getJob(api('jobs?date='+today,'GET'))).json();
const sendCheckpoint = (runId, files) => putCheckpoint(api('checkpoints','PUT',{date:today,runId,files}));
const checkpoint = () => getCheckpoint(api('checkpoints?date='+today,'GET'));
const runHeader = runId => runId === undefined ? {} : {'X-Briefing-Run-Id':runId};
const publish = (edition, runId) => POST(api('update','POST',edition,runHeader(runId)));
const upload = (language, runId, body = 'abc') => PUT(new Request(origin+'/api/upload?key='+today+'/'+language+'.mp3', {
  method:'PUT',body,headers:{...authorizedHeaders, ...runHeader(runId), 'X-Briefing-SHA256':checksum(body),'content-length':String(body.length)},
}));

async function ownedEdition() {
  const edition = JSON.parse(await readFile(new URL('../examples/edition.json',import.meta.url),'utf8'));
  edition.date = today;
  for (const language of ['en','zh']) {
    edition.media[language] = {audio:today+'/'+language+'.mp3',duration:edition.media[language].duration,bytes:3,sha256:checksum('abc')};
  }
  edition.quality = {policy:'source-first-v1',threshold:90,process:'chapter-review',stats:{approved:3,attempts:8},
    scores:{en:{accuracy:97},zh:{accuracy:95}},apiUsd:0.1};
  return edition;
}

describe('durable delivery', () => {
  let storage;
  beforeEach(() => {
    storage = versionedStorage();
    globalThis.__publisherTestEnv.BUCKET = storage;
  });

  test('automatic recovery preserves the no-spend instruction for approved scripts', async () => {
    await claim('one',{checkpointOnly:true});
    await status('one','failed',0.04,{retryable:true});
    const resumed = await claim('two',{resumeOf:'one',automatic:true,checkpointOnly:false});
    assert.equal((await resumed.json()).checkpointOnly,true);
    assert.equal((await status('two','generating',0.04,{pendingUsd:0.01})).status,409);
    assert.equal((await status('two','rendering',0.04)).status,200);
  });

  test('playback uses partial status only for a requested range', async () => {
    const {GET} = await import('../app/api/media/[...key]/route.ts');
    storage.get = async () => ({body:'abc',httpEtag:'"sample"',size:3,range:{offset:0,length:3},
      writeHttpMetadata() {}});
    for (const partial of [false,true]) {
      const result = await GET(new Request(origin+'/api/media/'+today+'/en.mp3',
        {headers:partial ? {range:'bytes=0-2'} : {}}));
      assert.equal(result.status,partial ? 206 : 200);
      assert.equal(result.headers.get('content-range'),partial ? 'bytes 0-2/3' : null);
    }
  });

  test('same-run retry carries outstanding reservations once and stays inside the daily limit', async () => {
    assert.equal((await claim('one')).status,201);
    assert.equal((await status('one','failed',1.75,{pendingUsd:0.25,retryable:true})).status,200);
    assert.equal((await status('one','rendering',2)).status,409);
    const retry = await claim('one',{resumeOf:'one'});
    assert.equal(retry.status,201);
    assert.equal((await retry.json()).priorApiUsd,2);
    assert.equal((await readJob()).pendingUsd,0);
    assert.equal((await status('one','generating',1.9)).status,409);
    assert.equal((await status('one','generating',2,{pendingUsd:3.01})).status,409);
    assert.equal((await status('one','generating',2,{pendingUsd:3})).status,200);
  });

  test('only one automatic recovery can win, with no stale-owner or blind retries', async () => {
    assert.equal((await claim('original')).status,201);
    assert.equal((await claim('too-early',{resumeOf:'original',automatic:true})).status,409);
    await status('original','failed',0.25,{retryable:true,pendingUsd:0.5});
    const contenders = await Promise.all(['a','b'].map(id => claim(id,{resumeOf:'original',automatic:true})));
    assert.deepEqual(contenders.map(r => r.status).sort(),[201,409]);
    const winner = await readJob();
    assert.equal(winner.apiUsd,0.75);
    assert.equal(winner.automaticAttempts,1);
    assert.equal((await status('original','published',1)).status,409);
    assert.equal((await status(winner.runId,'failed',1,{retryable:true})).status,200);
    assert.equal((await claim('again',{resumeOf:winner.runId,automatic:true})).status,409);
  });

  test('claims reject a past date, missing owner and non-retryable recovery', async () => {
    assert.equal((await claim('old',{date:'2001-01-01'})).status,400);
    assert.equal((await status('unknown','failed',0)).status,409);
    assert.equal((await claim('orphan',{resumeOf:'unknown'})).status,409);
    await claim('one');
    await status('one','failed',0.2);
    assert.equal((await claim('automatic',{resumeOf:'one',automatic:true})).status,409);
  });

  test('private fallback checkpoints survive handover and reject unknown files or owners', async () => {
    assert.equal((await getCheckpoint(new Request(origin+'/api/checkpoints?date='+today))).status,401);
    assert.equal((await putCheckpoint(new Request(origin+'/api/checkpoints',{method:'PUT',body:'{}'}))).status,401);
    assert.equal((await checkpoint()).status,404);
    const files = {'sources.json':{articles:[]},'selected.json':[],['assembly-'+'a'.repeat(24)+'/zh-facts-1.json']:{report:{}}};
    assert.equal((await sendCheckpoint('one',files)).status,409);
    await claim('one');
    for (const name of ['../sources.json','cost-ledger.json','bad.json','en.mp3']) {
      assert.equal((await sendCheckpoint('one',{...files,[name]:{}})).status,400);
    }
    assert.equal((await sendCheckpoint('one',files)).status,200);
    assert.deepEqual((await (await checkpoint()).json()).files,files);
    assert.deepEqual((await (await editions(new Request(origin+'/api/editions'))).json()).dates,[]);
    await status('one','failed',0.2,{retryable:true});
    assert.equal((await sendCheckpoint('one',files)).status,409);
    await claim('two',{resumeOf:'one',automatic:true});
    assert.equal((await (await checkpoint()).json()).runId,'one');
    assert.equal((await sendCheckpoint('one',files)).status,409);
    assert.equal((await sendCheckpoint('two',files)).status,200);
    assert.equal((await (await checkpoint()).json()).runId,'two');
  });

  test('a durable edition requires the rendering owner and matching media, then permits only identical retries', async () => {
    const edition = await ownedEdition();
    assert.equal((await publish(edition,'one')).status,409);
    assert.equal((await upload('en','one')).status,409);
    await claim('one');
    assert.equal((await upload('en','one')).status,409);
    await status('one','rendering',0.1);
    for (const bad of [undefined,'','wrong']) {
      assert.equal((await publish(edition,bad)).status,409);
      assert.equal((await upload('en',bad)).status,409);
    }
    assert.equal((await upload('en','one','partial')).status,200);
    assert.equal((await upload('en','one')).status,200);
    assert.equal((await publish(edition,'one')).status,409);
    const duplicates = await Promise.all([upload('zh','one'),upload('zh','one')]);
    assert.deepEqual(duplicates.map(response => response.status),[200,200]);
    const bad = structuredClone(edition);
    bad.media.zh.sha256 = checksum('xyz');
    assert.equal((await publish(bad,'one')).status,409);
    const first = await publish(edition,'one');
    assert.equal(first.status,200);
    assert.deepEqual((await first.json()).saved,edition);
    const key = 'editions/'+today+'.json';
    const original = await storage.head(key);
    assert.equal((await publish(edition,'one')).status,200);
    assert.equal((await publish({...edition,title:'Conflicting copy'},'one')).status,409);
    assert.equal((await upload('en','one','different')).status,409);
    assert.equal((await upload('en','one')).status,200);
    assert.equal((await storage.head(key)).etag,original.etag);
    assert.equal(await (await storage.get('media/'+today+'/en.mp3')).text(),'abc');
    await status('one','published',0.1);
    assert.equal((await publish(edition,'one')).status,409);
    assert.equal((await upload('en','one')).status,409);
  });

  test('concurrent conflicting editions cannot overwrite the winning commit', async () => {
    const edition = await ownedEdition();
    await claim('one');
    await status('one','rendering',0.1);
    await Promise.all([upload('en','one'),upload('zh','one')]);
    const contenders = [edition,{...edition,title:'Different title'}];
    const results = await Promise.all(contenders.map(value => publish(value,'one')));
    assert.deepEqual(results.map(response => response.status).sort(),[200,409]);
    const winner = contenders[results.findIndex(response => response.ok)];
    assert.deepEqual(await (await storage.get('editions/'+today+'.json')).json(),winner);
  });

  test('unknown commit outcome is recovered by reading the identical saved edition', async t => {
    const edition = await ownedEdition();
    await claim('one');
    await status('one','rendering',0);
    await upload('en','one');
    await upload('zh','one');
    const put = storage.put;
    t.mock.method(storage,'put',async (...args) => {
      await put(...args);
      throw Error('Connection lost after commit');
    },{times:1});
    assert.equal((await publish(edition,'one')).status,503);
    assert.equal((await publish(edition,'one')).status,200);
    assert.deepEqual(await (await storage.get('editions/'+today+'.json')).json(),edition);
  });

  test('malformed metadata is a client error while storage outages are retryable', async t => {
    const edition = await ownedEdition();
    for (const fields of [{bytes:0},{bytes:3.5},{sha256:'invalid'}]) {
      const bad = structuredClone(edition);
      Object.assign(bad.media.en,fields);
      assert.equal((await publish(bad,'one')).status,400);
    }
    t.mock.method(storage,'get',async () => {throw Error('temporary outage');});
    assert.equal((await upload('zh','one')).status,503);
    assert.equal((await publish(edition,'one')).status,503);
    assert.equal((await getJob(api('jobs','GET'))).status,503);
    assert.equal((await checkpoint()).status,503);
  });
});
