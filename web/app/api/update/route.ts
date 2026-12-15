import {bucket, response, requirePublisher} from '@/lib/storage';
import {editionSchema, mayPublish} from '@/lib/edition';
import type {EditionJob} from '@/lib/edition';
import {readLimitedJson} from '@/lib/publisher-auth';

function canonical(value: unknown) {
  return JSON.stringify(value, (_, item) => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return item;
    return Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]]));
  });
}

export async function POST(request: Request) {
  const denied = await requirePublisher(request, true);
  if (denied) return denied;
  if (request.headers.get('content-type')?.split(';')[0].trim().toLowerCase() !== 'application/json')
    return response({error:'JSON required'},415);
  let body: unknown;
  try {
    body = await readLimitedJson(request, 200000);
  } catch (error) {
    if (error instanceof RangeError) return response({error:'Edition too large'},413);
    return response({error:'Invalid edition JSON'},400);
  }
  const parsed = editionSchema.safeParse(body);
  if (!parsed.success) return response({error:'Invalid edition'},400);
  const edition = parsed.data;
  const runId = request.headers.get('X-Briefing-Run-Id');
  try {
    const storage = bucket();
    const job = await (await storage.get('jobs/'+edition.date+'.json'))?.json<EditionJob>();
    if (!mayPublish(runId, job)) return response({error:'Active rendering claim required'},409);
    for (const track of Object.values(edition.media)) {
      for (const key of [track.audio, track.video, track.poster]) {
        if (!key) continue;
        if (!key.startsWith(edition.date+'/')) return response({error:'Media date does not match edition'},400);
        const file = await storage.head('media/'+key);
        if (!file) return response({error:'Upload media before publishing',missing:key},409);
        if (runId && file.customMetadata?.runId !== runId)
          return response({error:'Media belongs to another run'},409);
        if (key === track.audio && track.bytes !== undefined && file.size !== track.bytes)
          return response({error:'Audio size mismatch'},409);
        if (key === track.audio && track.sha256 && file.customMetadata?.sha256 !== track.sha256.toLowerCase())
          return response({error:'Audio checksum mismatch'},409);
      }
    }
    const editionKey = 'editions/'+edition.date+'.json';
    // A lost HTTP response can cause identical retries. Only the first owner may create the edition.
    const options = {httpMetadata:{contentType:'application/json'}};
    const serialized = JSON.stringify(edition);
    if (runId) {
      await storage.put(editionKey, serialized, {...options, onlyIf:new Headers({'If-None-Match':'*'})});
    } else {
      await storage.put(editionKey, serialized, options);
    }
    const saved = await (await storage.get(editionKey))?.json();
    if (!saved) return response({error:'Unable to confirm publication'},503);
    if (canonical(saved) !== canonical(edition)) return response({error:'Another edition is already published'},409);
    return response({ok:true,date:edition.date,saved});
  } catch {
    return response({error:'Edition storage unavailable'},503);
  }
}
