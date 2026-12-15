import {bucket, response, requirePublisher} from '@/lib/storage';
import {mayPublish} from '@/lib/edition';
import type {EditionJob} from '@/lib/edition';

export async function PUT(request: Request) {
  const denied = await requirePublisher(request, true);
  if (denied) return denied;
  const key = new URL(request.url).searchParams.get('key');
  if (!key || !/^\d{4}-\d{2}-\d{2}\/(?:[a-f0-9]{12}\/)?(en|zh)\.(mp3|mp4|jpg)$/.test(key))
    return response({error:'Invalid media key'},400);
  const declared = request.headers.get('content-length');
  const size = Number(declared);
  if (!declared || !/^\d+$/.test(declared) || !Number.isSafeInteger(size) || size < 1 || size > 100*1024*1024)
    return response({error:'A media file between 1 byte and 100 MB is required'},413);
  if (!request.body) return response({error:'Missing media'},400);
  const contentType = key.endsWith('.mp3') ? 'audio/mpeg' : key.endsWith('.mp4') ? 'video/mp4' : 'image/jpeg';
  const runId = request.headers.get('X-Briefing-Run-Id');
  const date = key.slice(0,10);
  const mediaKey = 'media/'+key;
  try {
    const storage = bucket();
    const job = await (await storage.get('jobs/'+date+'.json'))?.json<EditionJob>();
    if (!mayPublish(runId, job)) return response({error:'Active rendering claim required'},409);
    if (!runId) {
      const object = await storage.put(mediaKey, request.body, {httpMetadata:{contentType}});
      return response({ok:true,key,size:object.size,etag:object.etag});
    }
    const sha256 = request.headers.get('X-Briefing-SHA256')?.toLowerCase();
    if (!sha256 || !/^[a-f0-9]{64}$/.test(sha256)) return response({error:'Invalid media checksum'},400);
    const old = await storage.head(mediaKey);
    if (old) {
      if (old.customMetadata?.runId !== runId) return response({error:'Media belongs to another run'},409);
      if (old.size === size && old.customMetadata.sha256 === sha256)
        return response({ok:true,key,size,etag:old.etag});
      if (await storage.head('editions/'+date+'.json')) return response({error:'Published media is immutable'},409);
    }
    // Validate the stream in R2. A retried upload may replace only its own uncommitted version.
    const object = await storage.put(mediaKey, request.body, {
      sha256, customMetadata:{runId,sha256}, httpMetadata:{contentType},
      onlyIf:old ? {etagMatches:old.etag} : new Headers({'If-None-Match':'*'}),
    });
    if (!object) {
      // A duplicate request may have completed between the initial lookup and the write.
      const winner = await storage.head(mediaKey);
      if (winner?.customMetadata?.runId === runId && winner.size === size && winner.customMetadata.sha256 === sha256)
        return response({ok:true,key,size,etag:winner.etag});
      return response({error:'Concurrent media upload'},409);
    }
    if (object.size !== size) return response({error:'Media size mismatch'},400);
    return response({ok:true,key,size,etag:object.etag});
  } catch {
    return response({error:'Media storage unavailable'},503);
  }
}
