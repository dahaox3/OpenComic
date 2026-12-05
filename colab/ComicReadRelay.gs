const QUEUE_PROPERTY = 'COMICREAD_QUEUE_V1';
const MAX_JOBS = 16;
const MAX_PENDING = 8;
const MAX_OUTPUT = 24 * 1024 * 1024;
const LEASE_MS = 75000;
const WORKER_TTL_MS = 50000;
const JOB_TTL_MS = 10 * 60000;
const RESULT_RETRY_MS = 60000;

// Run once from the Apps Script editor. The tokens are in Script Properties.
function initializeComicReadRelay() {
  const lock = LockService.getScriptLock();
  lock.waitLock(5000);
  try {
    const props = PropertiesService.getScriptProperties();
    const config = props.getProperties();
    const updates = {};
    const randomToken = () => Utilities.getUuid().replace(/-/g, '');
    if (!config.COMICREAD_MOBILE_TOKEN) updates.COMICREAD_MOBILE_TOKEN = randomToken() + randomToken();
    if (!config.COMICREAD_WORKER_TOKEN) updates.COMICREAD_WORKER_TOKEN = randomToken();
    if (!config.COMICREAD_FOLDER_ID) {
      updates.COMICREAD_FOLDER_ID = Drive.Files.create({
        name: 'ComicRead Colab 临时任务', mimeType: 'application/vnd.google-apps.folder',
      }, null, {fields: 'id'}).id;
    }
    props.setProperties(updates);
  } finally {
    lock.releaseLock();
  }
}

class RelayError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function jsonReply(status, data) {
  return ContentService.createTextOutput(JSON.stringify({status, data}))
    .setMimeType(ContentService.MimeType.JSON);
}

function doGet() {
  return jsonReply(405, {error: 'Use POST.'});
}

function doPost(event) {
  try {
    const text = event && event.postData && event.postData.contents;
    if (!text) throw new RelayError(400, 'Expected JSON.');
    if (text.length > Math.ceil(MAX_OUTPUT / 3) * 4 + 4096) {
      throw new RelayError(413, 'Image is too large.');
    }
    let request;
    try {
      request = JSON.parse(text);
    } catch (_) {
      throw new RelayError(400, 'Invalid JSON.');
    }
    if (!request || typeof request !== 'object') throw new RelayError(400, 'Invalid request.');
    const props = PropertiesService.getScriptProperties();
    const config = props.getProperties();
    if (!config.COMICREAD_FOLDER_ID || !config.COMICREAD_MOBILE_TOKEN
      || !config.COMICREAD_WORKER_TOKEN || config.COMICREAD_MOBILE_TOKEN === config.COMICREAD_WORKER_TOKEN) {
      throw new RelayError(503, 'Initialize the relay with two separate tokens.');
    }
    const isWorker = ['claim', 'heartbeat', 'finish', 'fail', 'offline'].includes(request.action);
    const token = isWorker ? config.COMICREAD_WORKER_TOKEN : config.COMICREAD_MOBILE_TOKEN;
    if (token.length < 32 || request.token !== token) throw new RelayError(401, 'Invalid token.');
    if (request.action === 'claim' && config[QUEUE_PROPERTY]) {
      const state = JSON.parse(config[QUEUE_PROPERTY]);
      const now = Date.now();
      if (state.worker && state.worker.id === request.worker && state.worker.fingerprint === request.fingerprint
        && state.worker.until - now > 35000 && state.jobs.every(job =>
          !['queued', 'processing'].includes(job.state) && job.expires > now
          && (!job.readAt || job.readAt + RESULT_RETRY_MS > now))) {
        return jsonReply(200, {job: null, cacheEpoch: state.cacheEpoch || 0});
      }
    }
    return jsonReply(200, transact(props, config.COMICREAD_FOLDER_ID, request));
  } catch (error) {
    if (error instanceof RelayError) return jsonReply(error.status, {error: error.message});
    console.warn('ComicRead relay operation failed.');
    return jsonReply(503, {error: 'Relay storage is busy. Retry shortly.'});
  }
}

function trashFiles(ids) {
  for (const id of ids) {
    if (!id) continue;
    try {
      Drive.Files.update({trashed: true}, id);
    } catch (_) {
      console.warn('Could not trash a temporary ComicRead file.');
    }
  }
}

function transact(props, folderId, request) {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(3500)) throw new RelayError(503, 'Relay is busy.');
  const created = [];
  const garbage = [];
  let committed = false;
  try {
    const before = props.getProperty(QUEUE_PROPERTY) || '{}';
    const state = JSON.parse(before);
    state.jobs = state.jobs || [];
    state.chapters = state.chapters || {};
    const now = Date.now();
    state.jobs = state.jobs.filter(job => {
      if (job.state === 'processing' && job.leaseUntil <= now) {
        job.state = 'queued';
        delete job.lease;
        delete job.leaseUntil;
      }
      if (job.expires <= now || (job.readAt && job.readAt + RESULT_RETRY_MS <= now)) {
        garbage.push(job.resultFile);
        return false;
      }
      return true;
    });
    const saveImage = (name, image, limit, type) => {
      if (typeof image !== 'string' || !image.length) throw new RelayError(400, 'Missing image.');
      if (image.length > Math.ceil(limit / 3) * 4) throw new RelayError(413, 'Image is too large.');
      let bytes;
      try {
        bytes = Utilities.base64Decode(image);
      } catch (_) {
        throw new RelayError(400, 'Invalid image encoding.');
      }
      if (!bytes.length || bytes.length > limit) throw new RelayError(413, 'Invalid image size.');
      const id = Drive.Files.create({name, mimeType: type, parents: [folderId]},
        Utilities.newBlob(bytes, type, name), {fields: 'id'}).id;
      created.push(id);
      return id;
    };
    const data = dispatch(state, request, now, saveImage, garbage);
    const referenced = new Set(state.jobs.map(job => job.chapter));
    for (const key of Object.keys(state.chapters)) {
      if (!referenced.has(key)) delete state.chapters[key];
    }
    const after = JSON.stringify(state);
    if (after !== before) {
      if (Utilities.newBlob(after).getBytes().length > 8500) throw new RelayError(429, 'The Colab queue is full.');
      props.setProperty(QUEUE_PROPERTY, after);
    }
    committed = true;
    return data;
  } finally {
    lock.releaseLock();
    trashFiles(committed ? garbage : created);
  }
}

function validJobId(id) {
  return typeof id === 'string' && /^[A-Za-z0-9_-]{20,80}$/.test(id);
}

function viewJob(job) {
  if (!job) throw new RelayError(404, 'Job has expired or does not exist.');
  return {id: job.id, state: job.state, cached: false, error: job.error};
}

function jobPriority(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : Number.MAX_SAFE_INTEGER;
}

function readImage(file) {
  const response = UrlFetchApp.fetch(`https://www.googleapis.com/drive/v3/files/${encodeURIComponent(file)}?alt=media`, {
    headers: {Authorization: `Bearer ${ScriptApp.getOAuthToken()}`},
    followRedirects: false,
    muteHttpExceptions: true,
  });
  if (response.getResponseCode() !== 200) throw new RelayError(503, 'Drive result is temporarily unavailable.');
  return Utilities.base64Encode(response.getContent());
}

function resultImage(job, now) {
  if (job.state !== 'ready') throw new RelayError(409, 'Result is not ready.');
  const image = readImage(job.resultFile);
  job.readAt = job.readAt || now;
  return {image, mime: 'image/webp'};
}

function dispatch(state, req, now, saveImage, garbage) {
  if (req.action === 'status') {
    if (!state.worker || state.worker.until <= now) {
      throw new RelayError(503, 'Colab is offline or warming up.');
    }
    return {protocol: 1, chapter_requests: true, inline_result: true, fingerprint: state.worker.fingerprint,
      paused: false, queued: state.jobs.filter(job => job.state === 'queued').length};
  }
  if (req.action === 'claim') return claimJob(state, req, now);
  if (req.action === 'offline') {
    if (state.worker && state.worker.id === req.worker) {
      delete state.worker;
      for (const job of state.jobs) {
        if (job.state === 'processing' && job.owner === req.worker) {
          job.state = 'queued';
          delete job.lease;
          delete job.leaseUntil;
        }
      }
    }
    return {};
  }
  if (req.action === 'clear') {
    if (state.jobs.some(job => job.state === 'queued' || job.state === 'processing')) {
      throw new RelayError(409, 'Wait for active jobs before clearing results.');
    }
    for (const job of state.jobs) garbage.push(job.resultFile);
    state.jobs = [];
    state.cacheEpoch = (state.cacheEpoch || 0) + 1;
    return {};
  }
  if (!validJobId(req.id)) throw new RelayError(400, 'Invalid job ID.');
  const job = state.jobs.find(entry => entry.id === req.id);
  if (['heartbeat', 'finish', 'fail'].includes(req.action)) {
    return updateJob(state, job, req, now, saveImage);
  }
  if (req.action === 'submit') {
    if (job) return viewJob(job);
    if (typeof req.chapter !== 'string' || req.chapter.length > 2048
      || !/^https?:\/\/[^\s]+$/i.test(req.chapter) || req.image !== undefined
      || !Number.isSafeInteger(req.page) || !Number.isSafeInteger(req.pageCount)
      || req.page < 1 || req.page > req.pageCount || req.pageCount > 10000) {
      throw new RelayError(400, 'Supply a chapter URL, page number and page count.');
    }
    if (!state.worker || state.worker.until <= now) {
      throw new RelayError(503, 'Colab is offline or warming up.');
    }
    if (state.jobs.filter(entry => entry.state === 'queued' || entry.state === 'processing').length >= MAX_PENDING) {
      throw new RelayError(429, 'The Colab queue is full.');
    }
    if (state.jobs.length >= MAX_JOBS) {
      const index = state.jobs.findIndex(entry => entry.readAt || ['cancelled', 'failed'].includes(entry.state));
      if (index < 0) throw new RelayError(429, 'Wait for previous results.');
      const [old] = state.jobs.splice(index, 1);
      garbage.push(old.resultFile);
    }
    const chapter = Object.keys(state.chapters).find(key => state.chapters[key] === req.chapter) || Utilities.getUuid();
    state.chapters[chapter] = req.chapter;
    const entry = {id: req.id, chapter, page: req.page, pageCount: req.pageCount,
      state: 'queued', priority: jobPriority(req.priority), expires: now + JOB_TTL_MS};
    state.jobs.push(entry);
    return viewJob(entry);
  }
  if (req.action === 'cancel' && !job) {
    const entry = {id: req.id, state: 'cancelled', expires: now + RESULT_RETRY_MS};
    if (state.jobs.length < MAX_JOBS) state.jobs.push(entry);
    return viewJob(entry);
  }
  if (!job) throw new RelayError(404, 'Job has expired or does not exist.');
  switch (req.action) {
    case 'job':
      return viewJob(job);
    case 'poll':
      return job.state === 'ready' ? {...viewJob(job), ...resultImage(job, now)} : viewJob(job);
    case 'priority':
      if (job.state === 'queued') job.priority = jobPriority(req.priority);
      return viewJob(job);
    case 'cancel':
      garbage.push(job.resultFile);
      delete job.resultFile;
      job.state = 'cancelled';
      job.expires = now + RESULT_RETRY_MS;
      return viewJob(job);
    case 'result':
      return resultImage(job, now);
    default:
      throw new RelayError(404, 'Unknown relay action.');
  }
}

function claimJob(state, req, now) {
  if (!validJobId(req.worker) || !/^[0-9a-f]{16,64}$/.test(req.fingerprint || '')) {
    throw new RelayError(400, 'Invalid worker identity.');
  }
  if (state.worker && state.worker.until > now && state.worker.id !== req.worker) {
    throw new RelayError(409, 'Another Colab worker is already running.');
  }
  if (!state.worker || state.worker.id !== req.worker || state.worker.until - now < 35000) {
    state.worker = {id: req.worker, fingerprint: req.fingerprint, until: now + WORKER_TTL_MS};
  }
  // Re-deliver the same lease if a response was lost after committing the claim.
  let job = state.jobs.find(entry => entry.state === 'processing' && entry.owner === req.worker);
  if (!job) {
    job = state.jobs.filter(entry => entry.state === 'queued').sort((a, b) => a.priority - b.priority)[0];
    if (!job) return {job: null, cacheEpoch: state.cacheEpoch || 0};
    job.state = 'processing';
    job.owner = req.worker;
    job.lease = Utilities.getUuid();
    job.leaseUntil = now + LEASE_MS;
  }
  return {job: {id: job.id, lease: job.lease, chapter: state.chapters[job.chapter], page: job.page, pageCount: job.pageCount},
    cacheEpoch: state.cacheEpoch || 0};
}

function updateJob(state, job, req, now, saveImage) {
  if (!job || job.owner !== req.worker || job.lease !== req.lease) {
    throw new RelayError(409, 'This job lease has expired.');
  }
  if (job.state === 'ready' && req.action === 'finish') return viewJob(job);
  if (job.state === 'failed' && req.action === 'fail') return viewJob(job);
  if (job.state !== 'processing' || !state.worker || state.worker.id !== req.worker) {
    throw new RelayError(409, 'This job is no longer processing.');
  }
  if (state.worker.until - now < 35000) state.worker.until = now + WORKER_TTL_MS;
  if (req.action === 'heartbeat') {
    if (job.leaseUntil - now < 45000) {
      job.leaseUntil = now + LEASE_MS;
      job.expires = now + JOB_TTL_MS;
    }
    return viewJob(job);
  }
  if (req.action === 'finish') {
    job.resultFile = saveImage(`${job.id}.webp`, req.image, MAX_OUTPUT, 'image/webp');
    job.state = 'ready';
  } else {
    job.state = 'failed';
    job.error = String(req.error || 'Colab inference failed.').slice(0, 150);
  }
  job.expires = now + JOB_TTL_MS;
  return viewJob(job);
}
