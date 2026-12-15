import assert from 'node:assert/strict';
import {test} from 'node:test';
import {archiveUrl, archiveView, playbackFormat} from '../lib/edition-navigation.ts';

const today = '2026-12-15';
const yesterday = '2026-12-14';
const morning = new Date('2026-12-15T16:45:00Z');

test('an idle homepage follows publication without pinning yesterday in the URL', () => {
  const before = archiveView([yesterday], null, '', morning);
  assert.equal(before.date, yesterday);
  assert.ok(before.waiting && before.delayed);
  const after = archiveView([today, yesterday], null, '', morning);
  assert.equal(after.date, today);
  assert.equal(after.waiting, false);
  assert.equal(archiveUrl('https://example.org/?date=' + yesterday, null), '/');
});

test('a requested but absent edition stays missing until the exact edition arrives', () => {
  for (const requested of [today, '2026-12-09', 'invalid', '']) {
    const view = archiveView([yesterday], requested, yesterday, morning);
    assert.equal(view.missing, true);
    assert.equal(view.date, '');
  }
  const published = archiveView([today, yesterday], today, '', morning);
  assert.equal(published.date, today);
  assert.equal(published.missing, false);
});

test('a listening session and an explicit archive choice both offer the newer briefing', () => {
  for (const [requested, reading] of [[null, yesterday], [yesterday, '']]) {
    const view = archiveView([today, yesterday], requested, reading, morning);
    assert.equal(view.date, yesterday);
    assert.equal(view.latest, today);
    assert.equal(view.newer, true);
    assert.equal(view.waiting, false);
  }
  assert.equal(archiveUrl('https://example.org/?source=email#workspace', yesterday), '/?source=email&date=2026-12-14#workspace');
  assert.equal(archiveUrl('https://example.org/?source=email&date=2026-12-14#workspace', null), '/?source=email#workspace');
});

test('availability uses Pacific time, including midnight and daylight saving time', () => {
  const viewAt = iso => archiveView([yesterday], null, '', new Date(iso));
  assert.equal(viewAt('2026-12-15T07:59:59Z').today, yesterday);
  assert.equal(viewAt('2026-12-15T08:00:00Z').today, today);
  assert.equal(viewAt('2026-12-15T16:44:59Z').delayed, false);
  assert.equal(viewAt('2026-12-15T16:45:00Z').delayed, true);
  assert.equal(viewAt('2026-07-15T15:44:59Z').delayed, false);
  assert.equal(viewAt('2026-07-15T15:45:00Z').delayed, true);
});

test('moving between editions or languages cannot strand audio in Watch mode', () => {
  assert.equal(playbackFormat('video', {audio: 'en.mp3'}), 'audio');
  assert.equal(playbackFormat('video', {audio: 'en.mp3', video: 'en.mp4'}), 'video');
  assert.equal(playbackFormat('audio', {video: 'zh.mp4'}), 'video');
  assert.equal(playbackFormat('audio', {audio: 'zh.mp3', video: 'zh.mp4'}), 'audio');
  assert.equal(playbackFormat('video', {}), 'audio');
});
