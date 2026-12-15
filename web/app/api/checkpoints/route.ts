import {bucket, response, requirePublisher} from '@/lib/storage';
import {readLimitedJson} from '@/lib/publisher-auth';

const filename = /^(?:sources|selected|selection-audit|chapter-selection|chapter-[a-f0-9]{64}|assembly-[a-f0-9]{24}\/(?:en|zh)-facts-1)\.json$/;
const datePattern = /^\d{4}-\d{2}-\d{2}$/;

export async function PUT(request: Request) {
  const denied = await requirePublisher(request,true);
  if (denied) return denied;
  try {
    const data = await readLimitedJson(request,6_000_000) as {
      date:string; runId:string; files:Record<string,unknown>
    };
    if (!data || !datePattern.test(data.date) || !data.runId || !data.files ||
        !data.files['sources.json'] || !Object.keys(data.files).every(name => filename.test(name)))
      return response({error:'Invalid checkpoint'},400);
    const job = await (await bucket().get('jobs/'+data.date+'.json'))?.json<{runId:string;state:string}>();
    if (!job || job.runId!==data.runId || !['generating','rendering'].includes(job.state))
      return response({error:'Claim required'},409);
    // Use a separate namespace from published editions and anonymous media.
    const key = 'private-checkpoints/'+data.date+'.json';
    const old = await bucket().head(key);
    const stored = await bucket().put(key,JSON.stringify(data),{
      onlyIf:old ? {etagMatches:old.etag} : new Headers({'If-None-Match':'*'}),
      httpMetadata:{contentType:'application/json'}
    });
    if (!stored) return response({error:'Concurrent checkpoint'},409);
    // Housekeeping failure must not invalidate the checkpoint just written.
    try {
      const cutoff = new Date(Date.now()-7*86400000).toISOString().slice(0,10);
      const page = await bucket().list({prefix:'private-checkpoints/',limit:100});
      const expired = page.objects.map(item=>item.key).filter(k=>k.slice('private-checkpoints/'.length,-5)<cutoff);
      if (expired.length) await bucket().delete(expired);
    } catch {console.warn('Could not prune old private checkpoints');}
    return response({ok:true});
  } catch (error) {
    if (error instanceof RangeError) return response({error:'Checkpoint too large'},413);
    if (error instanceof SyntaxError) return response({error:'Invalid JSON'},400);
    return response({error:'Checkpoint storage unavailable'},503);
  }
}

export async function GET(request: Request) {
  const denied = await requirePublisher(request);
  if (denied) return denied;
  const date = new URL(request.url).searchParams.get('date') || '';
  if (!datePattern.test(date)) return response({error:'Invalid date'},400);
  try {
    const stored = await bucket().get('private-checkpoints/'+date+'.json');
    return stored ? response(await stored.json()) : response({error:'No checkpoint'},404);
  } catch {return response({error:'Checkpoint storage unavailable'},503);}
}
