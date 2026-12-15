const pacific = new Intl.DateTimeFormat('en-US', {
  timeZone: 'America/Los_Angeles', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});

export function archiveView(dates: string[], requested: string | null, reading: string, now: Date) {
  const parts = Object.fromEntries(pacific.formatToParts(now).map(part => [part.type, part.value]));
  const today = `${parts.year}-${parts.month}-${parts.day}`;
  const latest = dates[0] || '';
  const missing = requested !== null && !dates.includes(requested);
  // Only an explicit archive choice or an active reader can pin an edition.
  const date = missing ? '' : requested ?? (reading || latest);
  const newer = !!date && latest > date;
  const waiting = requested === null && !newer && latest < today;
  const delayed = `${parts.hour}:${parts.minute}` >= '08:45';
  return {date, latest, missing, newer, waiting, today, delayed};
}

export function archiveUrl(href: string, date: string | null) {
  const url = new URL(href);
  if (date === null) url.searchParams.delete('date');
  else url.searchParams.set('date', date);
  return url.pathname + url.search + url.hash;
}

export function playbackFormat(preferred: 'audio' | 'video', track?: {audio?: string; video?: string}) {
  if (track?.video && (preferred === 'video' || !track.audio)) return 'video';
  return 'audio';
}
