import {bucket, response, requirePublisher} from '@/lib/storage';
import {readLimitedJson} from '@/lib/publisher-auth';
import {z} from 'zod';

const owner = z.object({
  date: z.string().regex(/^\d{4}-\d{2}-\d{2}$/),
  runId: z.string().min(1).max(100),
});
const claim = owner.extend({
  resumeOf: z.string().max(100).optional(),
  automatic: z.boolean().optional(),
  durable: z.boolean().optional(),
  checkpointOnly: z.boolean().optional(),
});
const update = owner.extend({
  state: z.enum(['generating', 'rendering', 'published', 'failed']),
  apiUsd: z.number().min(0).max(5),
  pendingUsd: z.number().min(0).max(5).default(0),
  message: z.string().max(240),
  retryable: z.boolean().default(false),
  approved: z.number().int().min(0).max(8).optional(),
  stage: z.string().max(50).optional(),
});
type Job = z.infer<typeof owner> & {
  state: string; apiUsd: number; pendingUsd?: number; automaticAttempts?: number;
  retryable?: boolean; durable?: boolean; checkpointOnly?: boolean; startedAt: string; updatedAt?: string;
};
function today() {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone:'America/Los_Angeles', year:'numeric', month:'2-digit', day:'2-digit'
  }).format(new Date());
}
function invalid(error: unknown) {
  if (error instanceof RangeError) return response({error:'Request too large'},413);
  if (error instanceof z.ZodError || error instanceof SyntaxError) return response({error:'Invalid job request'},400);
  return response({error:'Job storage unavailable'},503);
}

export async function POST(request: Request) {
  const denied = await requirePublisher(request,true);
  if (denied) return denied;
  try {
    const input = claim.parse(await readLimitedJson(request,2000));
    if (input.date !== today()) return response({error:'Only the current Pacific run date may be claimed'},400);
    const key = 'jobs/'+input.date+'.json';
    let priorApiUsd = 0;
    let previousEtag: string | undefined;
    let automaticAttempts = 0;
    if (input.resumeOf) {
      const previous = await bucket().get(key);
      if (!previous) return response({error:'No previous run'},409);
      const saved = await previous.json<Job>();
      if (saved.runId !== input.resumeOf || saved.state !== 'failed')
        return response({error:'Only the named failed run can be resumed'},409);
      if (saved.durable) input.durable = true;
      if (saved.checkpointOnly && (input.automatic || saved.runId === input.runId))
        input.checkpointOnly = true;
      automaticAttempts = saved.automaticAttempts || 0;
      if (input.automatic) {
        if (!saved.retryable || automaticAttempts >= 1) return response({error:'Automatic recovery blocked'},409);
        automaticAttempts++;
      }
      priorApiUsd = saved.apiUsd + (saved.pendingUsd || 0);
      previousEtag = previous.etag;
    }
    if (priorApiUsd > 5) return response({error:'Daily budget exceeded'},409);
    const job = {...input, state:'generating', apiUsd:priorApiUsd, pendingUsd:0,
      automaticAttempts, startedAt:new Date().toISOString()};
    const object = await bucket().put(key,JSON.stringify(job),{
      onlyIf:previousEtag ? {etagMatches:previousEtag} : new Headers({'If-None-Match':'*'}),
      httpMetadata:{contentType:'application/json'}
    });
    return object ? response({ok:true,priorApiUsd,checkpointVersion:1,checkpointOnly:input.checkpointOnly},201) : response({error:'Date already claimed'},409);
  } catch (error) {return invalid(error);}
}

export async function PATCH(request: Request) {
  const denied = await requirePublisher(request,true);
  if (denied) return denied;
  try {
    const input = update.parse(await readLimitedJson(request,3000));
    const key = 'jobs/'+input.date+'.json';
    const prior = await bucket().get(key);
    if (!prior) return response({error:'Claim required'},409);
    const saved = await prior.json<Job>();
    if (saved.runId !== input.runId) return response({error:'Run ownership mismatch'},409);
    if (saved.checkpointOnly && input.pendingUsd > 0)
      return response({error:'Checkpoint recovery cannot reserve new spend'},409);
    if (input.apiUsd < saved.apiUsd || input.apiUsd+input.pendingUsd > 5)
      return response({error:'Invalid spend or reservation'},409);
    if (saved.state === 'published' && input.state !== 'published')
      return response({error:'Published runs are final'},409);
    if (saved.state === 'failed' && !['failed','published'].includes(input.state))
      return response({error:'Reclaim the failed job first'},409);
    const written = await bucket().put(key,JSON.stringify({...saved,...input,updatedAt:new Date().toISOString()}),{
      onlyIf:{etagMatches:prior.etag},httpMetadata:{contentType:'application/json'}
    });
    return written ? response({ok:true}) : response({error:'Concurrent update'},409);
  } catch (error) {return invalid(error);}
}

export async function GET(request: Request) {
  const denied = await requirePublisher(request);
  if (denied) return denied;
  const date = new URL(request.url).searchParams.get('date') || today();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return response({error:'Invalid date'},400);
  try {
    const job = await bucket().get('jobs/'+date+'.json');
    return job ? response(await job.json()) : response({state:'not_started',date});
  } catch {return response({error:'Job storage unavailable'},503);}
}
