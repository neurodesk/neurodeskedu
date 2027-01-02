'use strict';

/**
 * Review issue reconciliation, filing, and auto-inject PR checks for
 * detect-new-notebooks.yml.
 *
 * Core invariant: a notebook receives nd_review_id = X in an auto-inject PR
 * only after this run has verified a conflict-free, eligible review issue in
 * neurodesk/neurodeskedu-reviews carrying exactly X and the expected initial
 * lifecycle state.
 *
 * Compatible with Node 22/24/26 (stdlib only, CommonJS).
 */

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');

const REVIEW_ID_RE = /^[A-Za-z0-9_-]{8,128}$/;
const SAFE_SOURCE_PATH_RE = /^[A-Za-z0-9._+()@/-]+$/;
const TRUSTED_AUTHORS = new Set(['OWNER', 'MEMBER', 'COLLABORATOR']);

// Labels that tools/generate_reviews_registry.py treats as collaborator-blessed
// even for untrusted issue authors (EDITOR_BLESSED_STATES).
const REGISTRY_BLESSED_LABELS = new Set([
  'reviewed',
  'review:accepted',
  'review:in-progress',
  'review:in progress',
  'review:stale',
]);

// Higher-precedence lifecycle labels that override review:queued in the registry.
const HIGHER_PRECEDENCE_LIFECYCLE_LABELS = new Set([
  'reviewed',
  'review:accepted',
  'review:in-progress',
  'review:in progress',
  'review:stale',
]);

const CLOSED_ELIGIBLE_LABELS = new Set([
  'reviewed',
  'review:accepted',
  'review:stale',
]);

// Open labels eligible for trusted authors (preserves tutorial-review:queued).
const OPEN_ELIGIBLE_LABELS = new Set([
  'review:queued',
  'tutorial-review:queued',
  ...REGISTRY_BLESSED_LABELS,
]);

// Precedence mirrors tools/generate_reviews_registry.py (lower rank = stronger;
// aliases mapping to the same registry state share a rank so tie-breaking by
// highest issue number matches the registry).
const LABEL_RANK = new Map([
  ['review:stale', 0],
  ['reviewed', 1],
  ['review:accepted', 1],
  ['review:in-progress', 2],
  ['review:in progress', 2],
  ['review:queued', 3],
  ['tutorial-review:queued', 3],
]);

const RETRYABLE_HTTP_STATUSES = new Set([429, 500, 502, 503, 504]);
const DEFAULT_MAX_PAGES = 50;
const DEFAULT_READ_RETRIES = 3;
const DEFAULT_RETRY_DELAY_MS = 1000;
const DEFAULT_CREATE_DELAY_MS = 1000;
const DEFAULT_PENDING_METADATA_WINDOW_MS = 30 * 60 * 1000; // 30 minutes
const REVIEW_QUEUED_LABEL = 'review:queued';
const TUTORIAL_REVIEW_QUEUED_LABEL = 'tutorial-review:queued';
const INITIAL_QUEUED_LABELS = new Set([
  REVIEW_QUEUED_LABEL,
  TUTORIAL_REVIEW_QUEUED_LABEL,
]);

function initialQueuedLabelForPath(sourcePath) {
  return typeof sourcePath === 'string' && sourcePath.startsWith('tutorials/')
    ? TUTORIAL_REVIEW_QUEUED_LABEL
    : REVIEW_QUEUED_LABEL;
}

// Matches Python str.splitlines() line boundaries and str.strip() whitespace
// (notably NOT stripping U+FEFF BOM, unlike JS String.prototype.trim()).
const PYTHON_LINE_SPLIT_RE = /\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]/;
const PYTHON_TRIM_RE = /^[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+|[\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+$/g;

function pyStrip(str) {
  return String(str).replace(PYTHON_TRIM_RE, '');
}

function sleep(ms) {
  if (!ms || ms <= 0) return Promise.resolve();
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function getHeader(headers, name) {
  if (!headers || typeof headers !== 'object') return '';
  const target = name.toLowerCase();
  for (const [k, v] of Object.entries(headers)) {
    if (k.toLowerCase() === target && typeof v === 'string') {
      return v;
    }
  }
  return '';
}

function getAllowedApiHost() {
  try {
    return new URL(process.env.GITHUB_API_URL || 'https://api.github.com').host.toLowerCase();
  } catch {
    return 'api.github.com';
  }
}

/**
 * Split an HTTP Link header into entries without breaking on commas inside <...>
 * or quoted parameter values. Fails closed on unterminated brackets or quotes.
 */
function splitLinkHeaderEntries(linkHeader) {
  const entries = [];
  let current = '';
  let inBrackets = false;
  let quoteChar = null;
  for (let i = 0; i < linkHeader.length; i++) {
    const ch = linkHeader[i];
    if (quoteChar !== null) {
      if (ch === quoteChar) quoteChar = null;
    } else if (ch === '"' || ch === "'") {
      quoteChar = ch;
    } else if (ch === '<') {
      if (inBrackets) {
        throw new Error(`Malformed GitHub Link header (nested '<'): ${linkHeader}`);
      }
      inBrackets = true;
    } else if (ch === '>') {
      if (!inBrackets) {
        throw new Error(`Malformed GitHub Link header (unmatched '>'): ${linkHeader}`);
      }
      inBrackets = false;
    } else if (ch === ',' && !inBrackets) {
      if (current.trim()) entries.push(current.trim());
      current = '';
      continue;
    }
    current += ch;
  }
  if (inBrackets || quoteChar !== null) {
    throw new Error(`Unterminated bracket or quote in GitHub Link header: ${linkHeader}`);
  }
  if (current.trim()) entries.push(current.trim());
  return entries;
}

/**
 * Fail-closed Link header rel="next" parser.
 * Any entry declaring a next relation (quoted, unquoted, or malformed) must
 * parse cleanly to an HTTPS URL on allowedHost with page === currentPage + 1.
 */
function parseLinkNextPage(linkHeader, currentPage, allowedHost = getAllowedApiHost()) {
  if (!linkHeader) return null;
  if (typeof linkHeader !== 'string') {
    throw new Error('Malformed GitHub Link header (non-string)');
  }

  const entries = splitLinkHeaderEntries(linkHeader);
  let nextUrl = null;

  for (const entry of entries) {
    const relParamMatch = entry.match(/;\s*rel\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s;,]+))/i);
    if (!relParamMatch) {
      if (/\brel\s*=|\bnext\b/i.test(entry)) {
        throw new Error(`Malformed GitHub Link header entry: ${entry}`);
      }
      continue;
    }
    const relRaw = (relParamMatch[1] ?? relParamMatch[2] ?? relParamMatch[3] ?? '').trim();
    const relTokens = relRaw.toLowerCase().split(/\s+/).filter(Boolean);
    if (!relTokens.includes('next')) continue;

    const urlMatch = entry.match(/^<([^>]+)>\s*;/);
    if (!urlMatch) {
      throw new Error(`Malformed GitHub pagination Link entry for rel="next": ${entry}`);
    }
    if (nextUrl !== null) {
      throw new Error(`Multiple rel="next" entries in GitHub Link header: ${linkHeader}`);
    }
    nextUrl = urlMatch[1];
  }

  if (nextUrl === null) {
    return null;
  }

  let parsed;
  try {
    parsed = new URL(nextUrl, `https://${allowedHost}`);
  } catch {
    throw new Error(`Invalid GitHub pagination Link URL: ${nextUrl}`);
  }
  if (parsed.protocol !== 'https:' || parsed.host.toLowerCase() !== allowedHost) {
    throw new Error(`Unexpected GitHub pagination host: ${parsed.origin}`);
  }
  const nextPageRaw = parsed.searchParams.get('page');
  const nextPage = Number(nextPageRaw);
  if (!Number.isInteger(nextPage) || nextPage !== currentPage + 1) {
    throw new Error(
      `Unexpected GitHub pagination next page: expected ${currentPage + 1}, got ${nextPageRaw}`
    );
  }
  return nextPage;
}

function isRetryableReadError(err) {
  if (!err || typeof err !== 'object') return false;
  const status = err.status ?? err.statusCode ?? err.response?.status;
  if (typeof status === 'number') {
    return RETRYABLE_HTTP_STATUSES.has(status);
  }
  return true;
}

async function withReadRetries(
  fn,
  { retries = DEFAULT_READ_RETRIES, retryDelayMs = DEFAULT_RETRY_DELAY_MS } = {}
) {
  const attempts = Math.max(1, retries);
  let lastErr;
  for (let attempt = 1; attempt <= attempts; attempt++) {
    try {
      return await fn();
    } catch (err) {
      lastErr = err;
      if (attempt >= attempts || !isRetryableReadError(err)) {
        throw err;
      }
      await sleep(retryDelayMs * attempt);
    }
  }
  throw lastErr;
}

function normalizeSourcePath(raw) {
  if (typeof raw !== 'string') return '';
  let cleaned = raw.trim();
  if (!cleaned || cleaned === '_No response_') return '';
  cleaned = cleaned.replace(/^`+|`+$/g, '').trim();
  while (cleaned.startsWith('./')) {
    cleaned = cleaned.slice(2);
  }
  if (cleaned.startsWith('books/')) {
    cleaned = cleaned.slice('books/'.length);
    while (cleaned.startsWith('./')) {
      cleaned = cleaned.slice(2);
    }
  }
  return cleaned;
}

function isValidSourcePath(sourcePath) {
  if (typeof sourcePath !== 'string' || !sourcePath) return false;
  if (!SAFE_SOURCE_PATH_RE.test(sourcePath)) return false;
  if (sourcePath.startsWith('/') || sourcePath.startsWith('-')) return false;
  if (!sourcePath.endsWith('.ipynb') && !sourcePath.endsWith('.md')) return false;
  const parts = sourcePath.split('/');
  if (parts.some((p) => p === '' || p === '.' || p === '..')) return false;
  return true;
}

/**
 * Parse every <!-- nd-review... --> block matching tools/generate_reviews_registry.py's
 * broad regex (`<!--\s*nd-review\s*(.*?)\s*-->`), capturing ALL review_id and
 * source_path values before overwriting duplicate keys so collisions never vanish.
 */
function parseNdReviewBlocks(body) {
  if (typeof body !== 'string' || !body) {
    return { blocks: [] };
  }

  const blocks = [];
  const re = /<!--\s*nd-review([\s\S]*?)-->/gi;
  let match;
  while ((match = re.exec(body)) !== null) {
    const rawInner = match[1];
    const isCanonicalHeader = rawInner.length === 0 || /^\s/.test(rawInner);
    const fields = {};
    const duplicateKeys = [];
    const caseMismatchKeys = [];
    const reviewIdValues = [];
    const sourcePathValues = [];

    for (const rawLine of rawInner.split(PYTHON_LINE_SPLIT_RE)) {
      const line = pyStrip(rawLine);
      if (!line || line.startsWith('#')) continue;
      const idx = line.indexOf(':');
      if (idx === -1) continue;
      const key = pyStrip(line.slice(0, idx));
      const lowerKey = key.toLowerCase();
      const value = pyStrip(line.slice(idx + 1));

      if ((lowerKey === 'review_id' || lowerKey === 'source_path') && key !== lowerKey) {
        caseMismatchKeys.push(key);
        continue;
      }

      if (key === 'review_id') {
        reviewIdValues.push(value);
      } else if (key === 'source_path') {
        sourcePathValues.push(value);
      }

      if (Object.prototype.hasOwnProperty.call(fields, key) && fields[key] !== value) {
        duplicateKeys.push(key);
      }
      fields[key] = value;
    }

    blocks.push({
      isCanonicalHeader,
      fields,
      duplicateKeys,
      caseMismatchKeys,
      reviewIdValues,
      sourcePathValues,
    });
  }
  return { blocks };
}

function parseFormSourcePath(body) {
  if (typeof body !== 'string' || !body) return null;
  const normalized = body.replace(/\r\n/g, '\n').replace(/\r/g, '\n');
  const match = normalized.match(
    /^###[ \t]*Source path \(relative to books\/\)[ \t]*\n(?:[ \t]*\n)*[ \t]*([^\n]+)/im
  );
  if (!match) return null;
  const cleaned = normalizeSourcePath(match[1]);
  return cleaned || null;
}

function parseLabelsStrict(issue) {
  if (!Array.isArray(issue?.labels)) {
    return { valid: false, names: [] };
  }
  const names = [];
  for (const label of issue.labels) {
    if (typeof label === 'string') {
      const trimmed = label.trim();
      if (!trimmed) return { valid: false, names: [] };
      names.push(trimmed);
    } else if (label && typeof label === 'object' && typeof label.name === 'string') {
      const trimmed = label.name.trim();
      if (!trimmed) return { valid: false, names: [] };
      names.push(trimmed);
    } else {
      return { valid: false, names: [] };
    }
  }
  return { valid: true, names };
}

function hasLabel(labelsLower, targetSet) {
  for (const label of labelsLower) {
    if (targetSet.has(label)) return true;
  }
  return false;
}

function bestLabelRank(labelsLower) {
  let best = 4;
  for (const label of labelsLower) {
    const rank = LABEL_RANK.get(label);
    if (rank !== undefined && rank < best) best = rank;
  }
  return best;
}

function parseTimestampMs(raw) {
  if (typeof raw !== 'string' || !raw.trim()) return null;
  const ms = Date.parse(raw);
  return Number.isFinite(ms) ? ms : null;
}

function parseReviewIssue(issue) {
  const number = issue?.number;
  const state = typeof issue?.state === 'string' ? issue.state.toLowerCase() : '';
  const hasStringBody = typeof issue?.body === 'string';
  const body = hasStringBody ? issue.body : '';
  const htmlUrl = typeof issue?.html_url === 'string' ? issue.html_url : '';
  const authorAssociation = typeof issue?.author_association === 'string'
    ? issue.author_association.toUpperCase()
    : '';
  const createdAtMs = parseTimestampMs(issue?.created_at);
  const parsedLabels = parseLabelsStrict(issue);
  const labels = parsedLabels.names;
  const labelsLower = labels.map((l) => l.toLowerCase());

  const { blocks } = parseNdReviewBlocks(body);
  const hasBlock = blocks.length > 0;
  const allReviewIds = new Set();
  const blockSourcePaths = new Set();
  const blockErrors = [];

  if (blocks.length > 1) {
    blockErrors.push(`multiple <!-- nd-review... --> blocks (${blocks.length}) in issue body`);
  }

  for (const block of blocks) {
    if (!block.isCanonicalHeader) {
      blockErrors.push('non-canonical <!-- nd-review... --> header lacks whitespace delimiter');
    }
    if (block.duplicateKeys.length > 0) {
      blockErrors.push(`conflicting keys in nd-review block: ${block.duplicateKeys.join(', ')}`);
    }
    if (block.caseMismatchKeys.length > 0) {
      blockErrors.push(`non-canonical key casing in nd-review block: ${block.caseMismatchKeys.join(', ')}`);
    }
    for (const rid of block.reviewIdValues) {
      if (!REVIEW_ID_RE.test(rid)) {
        blockErrors.push(`invalid review_id "${rid}"`);
      } else {
        allReviewIds.add(rid);
      }
    }
    for (const rawSp of block.sourcePathValues) {
      const sp = normalizeSourcePath(rawSp);
      if (!isValidSourcePath(sp)) {
        blockErrors.push(`invalid block source_path "${rawSp}"`);
      } else {
        blockSourcePaths.add(sp);
      }
    }
  }

  if (allReviewIds.size > 1) {
    blockErrors.push(`multiple review_ids in issue body (${[...allReviewIds].join(', ')})`);
  }
  if (blockSourcePaths.size > 1) {
    blockErrors.push(`multiple block source_paths in issue body (${[...blockSourcePaths].join(', ')})`);
  }

  // Only a single canonical block establishes canonical identity; this guarantees
  // the first registry-matched block itself holds both review_id and source_path.
  const firstBlock = blocks.length === 1 && blocks[0].isCanonicalHeader ? blocks[0] : null;
  const firstRid = firstBlock && REVIEW_ID_RE.test(firstBlock.fields.review_id || '')
    ? firstBlock.fields.review_id
    : null;
  const firstSpRaw = firstBlock ? normalizeSourcePath(firstBlock.fields.source_path || '') : '';
  const firstSp = isValidSourcePath(firstSpRaw) ? firstSpRaw : null;

  const reviewId = blocks.length === 1 && allReviewIds.size === 1 ? firstRid : null;
  const blockSourcePath = blocks.length === 1 && blockSourcePaths.size === 1 ? firstSp : null;

  if (hasBlock && blockErrors.length === 0) {
    if (!reviewId) {
      blockErrors.push('nd-review block is missing a valid review_id');
    }
    if (!blockSourcePath) {
      blockErrors.push('nd-review block is missing a valid source_path');
    }
  }

  const formSourcePath = parseFormSourcePath(body);
  const formPathValid = formSourcePath !== null && isValidSourcePath(formSourcePath);

  let hasPathConflict = false;
  if (blockSourcePath && formSourcePath && blockSourcePath !== formSourcePath) {
    hasPathConflict = true;
    blockErrors.push(
      `conflicting form/block source_path (block="${blockSourcePath}", form="${formSourcePath}")`
    );
  }

  const referencedPaths = new Set();
  for (const sp of blockSourcePaths) referencedPaths.add(sp);
  if (formPathValid) {
    referencedPaths.add(formSourcePath);
  }

  const trusted = TRUSTED_AUTHORS.has(authorAssociation);
  const hasOpenEligibleLabel = hasLabel(labelsLower, OPEN_ELIGIBLE_LABELS);
  const hasClosedEligibleLabel = hasLabel(labelsLower, CLOSED_ELIGIBLE_LABELS);
  const hasRegistryBlessedLabel = hasLabel(labelsLower, REGISTRY_BLESSED_LABELS);
  const hasHigherLifecycleLabel = hasLabel(labelsLower, HIGHER_PRECEDENCE_LIFECYCLE_LABELS);

  return {
    number,
    state,
    has_string_body: hasStringBody,
    has_valid_labels: parsedLabels.valid,
    html_url: htmlUrl,
    author_association: authorAssociation,
    created_at_ms: createdAtMs,
    trusted,
    labels,
    labels_lower: labelsLower,
    has_block: hasBlock,
    review_id: reviewId,
    all_review_ids: allReviewIds,
    block_source_path: blockSourcePath,
    form_source_path: formSourcePath,
    form_path_valid: formPathValid,
    referenced_paths: referencedPaths,
    has_path_conflict: hasPathConflict,
    block_errors: blockErrors,
    has_open_eligible_label: hasOpenEligibleLabel,
    has_closed_eligible_label: hasClosedEligibleLabel,
    has_registry_blessed_label: hasRegistryBlessedLabel,
    has_higher_lifecycle_label: hasHigherLifecycleLabel,
    label_rank: bestLabelRank(labelsLower),
  };
}

/**
 * Explicit fail-closed paginated list of all non-PR issues in the reviews repo.
 * Avoids @octokit/plugin-paginate-rest's HTTP 409 empty-page trap.
 */
async function listAllReviewIssues(
  github,
  {
    owner,
    repo,
    maxPages = DEFAULT_MAX_PAGES,
    requireNonEmpty = true,
    retries = DEFAULT_READ_RETRIES,
    retryDelayMs = DEFAULT_RETRY_DELAY_MS,
    allowedHost = getAllowedApiHost(),
  }
) {
  const byNumber = new Map();
  let page = 1;
  let prevHadNext = false;

  for (let pageCount = 0; pageCount < maxPages; pageCount++) {
    const response = await withReadRetries(
      () =>
        github.rest.issues.listForRepo({
          owner,
          repo,
          state: 'all',
          sort: 'created',
          direction: 'asc',
          per_page: 100,
          page,
        }),
      { retries, retryDelayMs }
    );

    if (!response || response.status !== 200) {
      throw new Error(
        `GitHub issues.listForRepo returned unexpected HTTP status ${response?.status} on page ${page}`
      );
    }
    if (!Array.isArray(response.data)) {
      throw new Error(`GitHub issues.listForRepo returned non-array payload on page ${page}`);
    }

    const linkHeader = getHeader(response.headers, 'link');
    const nextPage = parseLinkNextPage(linkHeader, page, allowedHost);

    if (response.data.length === 0) {
      if (nextPage !== null) {
        throw new Error(`Unexpected empty page ${page} with rel="next" in issues.listForRepo`);
      }
      if (prevHadNext) {
        throw new Error(
          `Unexpected empty continuation page ${page} after previous rel="next" in issues.listForRepo`
        );
      }
    }

    for (const item of response.data) {
      if (!item || typeof item !== 'object') {
        throw new Error(`Malformed issue object on page ${page}`);
      }
      if (item.pull_request) continue;
      if (typeof item.number !== 'number' || !Number.isInteger(item.number) || item.number <= 0) {
        throw new Error(`Issue missing valid integer number on page ${page}`);
      }
      if (!Array.isArray(item.labels)) {
        throw new Error(`Issue #${item.number} missing labels array on page ${page}`);
      }
      byNumber.set(item.number, item);
    }

    if (nextPage === null) {
      const issues = [...byNumber.values()].sort((a, b) => a.number - b.number);
      if (requireNonEmpty && issues.length === 0) {
        throw new Error(
          `Refusing to reconcile against an empty review issue list from ${owner}/${repo}`
        );
      }
      return issues;
    }

    prevHadNext = true;
    page = nextPage;
  }

  throw new Error(`GitHub issues.listForRepo exceeded ${maxPages} pages for ${owner}/${repo}`);
}

function isRecentPendingIssue(parsed, nowMs, pendingMetadataWindowMs) {
  if (parsed.created_at_ms === null) return false;
  const ageMs = nowMs - parsed.created_at_ms;
  // Allow slight clock skew up to 5 minutes ahead, cap age at pendingMetadataWindowMs.
  return ageMs >= -5 * 60 * 1000 && ageMs <= pendingMetadataWindowMs;
}

function classifyIssueForPath(parsed, { nowMs, pendingMetadataWindowMs }) {
  // Never automatically reuse untrusted authors' bodies (they remain author-editable
  // after an editor applies a label).
  if (!parsed.trusted) {
    if (parsed.has_registry_blessed_label) {
      // Closed unreviewed untrusted issues are not published by the registry,
      // but open or reviewed/stale registry-blessed untrusted issues are.
      const isClosedUnreviewed = parsed.state === 'closed' && !parsed.has_closed_eligible_label;
      if (!isClosedUnreviewed) {
        return {
          bucket: 'untrusted_blessed',
          reason: `issue #${parsed.number} has a registry-blessed label but is authored by an untrusted user (${parsed.author_association || 'UNKNOWN'}); manual verification required`,
        };
      }
    }
    if (
      parsed.state === 'open' &&
      !parsed.has_block &&
      hasLabel(parsed.labels_lower, INITIAL_QUEUED_LABELS) &&
      isRecentPendingIssue(parsed, nowMs, pendingMetadataWindowMs)
    ) {
      return {
        bucket: 'untrusted_pending',
        reason: `recent open issue #${parsed.number} with queued label is awaiting its nd-review metadata block`,
      };
    }
    return {
      bucket: 'untrusted_noise',
      reason: `issue #${parsed.number} is from untrusted author (${parsed.author_association || 'UNKNOWN'}) without a registry-blessed label`,
    };
  }

  // Trusted author (OWNER / MEMBER / COLLABORATOR):
  // Check closed-unreviewed BEFORE metadata errors so closing a malformed
  // duplicate clears the block once a trusted eligible issue exists.
  if (parsed.state === 'closed' && !parsed.has_closed_eligible_label) {
    return {
      bucket: 'closed_unreviewed',
      reason: `closed issue #${parsed.number} lacks reviewed/stale eligibility`,
    };
  }

  if (!parsed.has_valid_labels) {
    return { bucket: 'invalid', reason: `issue #${parsed.number} has malformed labels` };
  }

  if (parsed.block_errors.length > 0 || parsed.has_path_conflict) {
    return { bucket: 'invalid', reason: parsed.block_errors.join('; ') };
  }

  if (parsed.state === 'closed') {
    if (parsed.has_closed_eligible_label && parsed.has_block && parsed.review_id && parsed.block_source_path) {
      return { bucket: 'eligible', needsLabelRepair: false };
    }
    return {
      bucket: 'invalid',
      reason: `closed reviewed/stale issue #${parsed.number} is missing a canonical nd-review block`,
    };
  }

  if (parsed.state === 'open') {
    if (!parsed.has_block) {
      if (
        hasLabel(parsed.labels_lower, INITIAL_QUEUED_LABELS) &&
        isRecentPendingIssue(parsed, nowMs, pendingMetadataWindowMs)
      ) {
        return {
          bucket: 'trusted_pending',
          reason: `recent open issue #${parsed.number} with queued label is awaiting its nd-review metadata block`,
        };
      }
      return {
        bucket: 'invalid',
        reason: `open issue #${parsed.number} is missing its nd-review metadata block and is either missing a queued label or past the initialization window`,
      };
    }

    if (!parsed.review_id || !parsed.block_source_path) {
      return {
        bucket: 'invalid',
        reason: `open issue #${parsed.number} has an incomplete nd-review block`,
      };
    }

    if (parsed.has_open_eligible_label) {
      return { bucket: 'eligible', needsLabelRepair: false };
    }

    // Open trusted issue with valid canonical nd-review block but no review
    // lifecycle label: can be repaired via additive addLabels (initial queued
    // label) on retry (recovering from a previous create whose label dropped).
    return { bucket: 'needs_label_repair', needsLabelRepair: true };
  }

  return {
    bucket: 'invalid',
    reason: `issue #${parsed.number} has unexpected state "${parsed.state}"`,
  };
}

function chooseCanonicalIssue(items) {
  return [...items].sort((a, b) => {
    // Prefer already-labeled eligible issues over needs_label_repair
    const repairDiff = Number(a.needsLabelRepair) - Number(b.needsLabelRepair);
    if (repairDiff !== 0) return repairDiff;
    // Stronger lifecycle label precedence
    const rankDiff = a.parsed.label_rank - b.parsed.label_rank;
    if (rankDiff !== 0) return rankDiff;
    // Highest issue number wins (mirrors generate_reviews_registry.py)
    return b.parsed.number - a.parsed.number;
  })[0];
}

/**
 * Reconcile missing-ID notebooks against all review issues and current books/
 * UUID ownership.
 *
 * Returns { reconciled, quarantined, deferred, ignoredWarnings }.
 */
function reconcileCandidates({
  candidates,
  issues,
  owners,
  nowMs = Date.now(),
  pendingMetadataWindowMs = DEFAULT_PENDING_METADATA_WINDOW_MS,
}) {
  if (!owners || typeof owners !== 'object' || Array.isArray(owners)) {
    throw new Error('UUID ownership map (owners) must be a plain object');
  }

  const parsedIssues = issues.map(parseReviewIssue);

  // Index issues by referenced path, by EVERY claimed review_id (including
  // multi-block, duplicate-key, and non-canonical <!-- nd-review... --> blocks
  // so collisions never disappear from the index), and by missing-extension
  // open form variants.
  const issuesByPath = new Map();
  const issuesByReviewId = new Map();
  const openFormStemIssues = new Map();

  for (const parsed of parsedIssues) {
    for (const sp of parsed.referenced_paths) {
      if (!issuesByPath.has(sp)) issuesByPath.set(sp, []);
      issuesByPath.get(sp).push(parsed);
    }

    const isClosedUnreviewed = parsed.state === 'closed' && !parsed.has_closed_eligible_label;
    if (!isClosedUnreviewed && (parsed.trusted || parsed.has_registry_blessed_label)) {
      for (const rid of parsed.all_review_ids) {
        if (!issuesByReviewId.has(rid)) issuesByReviewId.set(rid, []);
        issuesByReviewId.get(rid).push(parsed);
      }
    }

    if (
      parsed.state === 'open' &&
      parsed.form_source_path &&
      !parsed.form_path_valid &&
      !parsed.form_source_path.endsWith('.ipynb') &&
      !parsed.form_source_path.endsWith('.md')
    ) {
      const key = parsed.form_source_path;
      if (!openFormStemIssues.has(key)) openFormStemIssues.set(key, []);
      openFormStemIssues.get(key).push(parsed);
    }
  }

  const normalizedOwners = new Map();
  for (const [rid, paths] of Object.entries(owners)) {
    const list = Array.isArray(paths) ? paths : [paths];
    normalizedOwners.set(rid, [...new Set(list.filter(Boolean))].sort());
  }

  const allocatedNewIds = new Set();
  const allocateFreshUuid = (preferred) => {
    const isTaken = (id) =>
      !id ||
      !REVIEW_ID_RE.test(id) ||
      issuesByReviewId.has(id) ||
      normalizedOwners.has(id) ||
      allocatedNewIds.has(id);
    let candidateId = preferred;
    while (isTaken(candidateId)) {
      candidateId = crypto.randomUUID();
    }
    allocatedNewIds.add(candidateId);
    return candidateId;
  };

  const results = [];
  const ignoredWarnings = [];
  const reusedIdToIndexes = new Map();

  for (const item of candidates) {
    const sourcePath = item.source_path;
    const matched = issuesByPath.get(sourcePath) || [];

    if (matched.length === 0) {
      const stem = sourcePath.endsWith('.ipynb') ? sourcePath.slice(0, -'.ipynb'.length) : null;
      const stemMatches = stem ? openFormStemIssues.get(stem) || [] : [];
      if (stemMatches.length > 0) {
        const nums = stemMatches.map((p) => p.number).sort((a, b) => a - b);
        results.push({
          source_path: sourcePath,
          review_id: null,
          disposition: 'quarantine',
          issue_numbers: nums,
          reason: `open issue(s) ${nums.map((n) => `#${n}`).join(', ')} reference "${stem}" without .ipynb extension`,
        });
        continue;
      }

      const freshId = allocateFreshUuid(item.review_id);
      results.push({
        source_path: sourcePath,
        review_id: freshId,
        disposition: 'create_new',
      });
      continue;
    }

    const classified = matched.map((parsed) => ({
      parsed,
      ...classifyIssueForPath(parsed, { nowMs, pendingMetadataWindowMs }),
    }));

    const matchedNumbers = matched.map((p) => p.number).sort((a, b) => a - b);

    const hardBlockers = classified.filter((c) =>
      c.bucket === 'invalid' || c.bucket === 'untrusted_blessed'
    );
    if (hardBlockers.length > 0) {
      results.push({
        source_path: sourcePath,
        review_id: null,
        disposition: 'quarantine',
        issue_numbers: matchedNumbers,
        reason: hardBlockers.map((b) => `#${b.parsed.number}: ${b.reason}`).join('; '),
      });
      continue;
    }

    const reusable = classified.filter((c) =>
      c.bucket === 'eligible' || c.bucket === 'needs_label_repair'
    );
    const trustedPending = classified.filter((c) => c.bucket === 'trusted_pending');
    const untrustedPending = classified.filter((c) => c.bucket === 'untrusted_pending');
    const softCollisions = classified.filter((c) =>
      c.bucket === 'closed_unreviewed' || c.bucket === 'untrusted_noise'
    );

    if (reusable.length === 0) {
      const allPending = [...trustedPending, ...untrustedPending];
      if (allPending.length > 0) {
        if (softCollisions.length > 0) {
          results.push({
            source_path: sourcePath,
            review_id: null,
            disposition: 'quarantine',
            issue_numbers: matchedNumbers,
            reason: `ambiguous match: pending-metadata issue(s) (${allPending
              .map((p) => `#${p.parsed.number}`)
              .join(', ')}) coexist with other issue(s) for ${sourcePath}`,
          });
        } else {
          results.push({
            source_path: sourcePath,
            review_id: null,
            disposition: 'defer_pending_metadata',
            issue_numbers: allPending.map((p) => p.parsed.number).sort((a, b) => a - b),
            reason: allPending.map((p) => p.reason).join('; '),
          });
        }
        continue;
      }

      // Only closed_unreviewed (e.g. #49) or untrusted unblessed issues exist:
      // quarantine so editors review before creating a duplicate.
      results.push({
        source_path: sourcePath,
        review_id: null,
        disposition: 'quarantine',
        issue_numbers: matchedNumbers,
        reason: softCollisions.map((b) => `#${b.parsed.number}: ${b.reason}`).join('; '),
      });
      continue;
    }

    // Trusted reusable issue(s) exist. A trusted pending issue alongside them is
    // still ambiguous and must quarantine, whereas untrusted pending/noise and
    // closed-unreviewed duplicates are warned and ignored so public form spam
    // or closed duplicates cannot DoS a valid notebook's intake.
    if (trustedPending.length > 0) {
      results.push({
        source_path: sourcePath,
        review_id: null,
        disposition: 'quarantine',
        issue_numbers: matchedNumbers,
        reason: `ambiguous match: trusted pending-metadata issue(s) (${trustedPending
          .map((p) => `#${p.parsed.number}`)
          .join(', ')}) coexist with initialized trusted issue(s) (${reusable
          .map((r) => `#${r.parsed.number}`)
          .join(', ')}) for ${sourcePath}`,
      });
      continue;
    }

    const ignoredSoft = [...softCollisions, ...untrustedPending];
    if (ignoredSoft.length > 0) {
      ignoredWarnings.push(
        `Ignoring non-eligible issue(s) ${ignoredSoft
          .map((s) => `#${s.parsed.number} (${s.bucket})`)
          .join(', ')} for ${sourcePath} because trusted eligible issue(s) ${reusable
          .map((r) => `#${r.parsed.number}`)
          .join(', ')} exist.`
      );
    }

    const distinctIds = new Set(reusable.map((r) => r.parsed.review_id));
    if (distinctIds.size !== 1) {
      results.push({
        source_path: sourcePath,
        review_id: null,
        disposition: 'quarantine',
        issue_numbers: reusable.map((r) => r.parsed.number).sort((a, b) => a - b),
        reason: `conflicting review_ids across matching trusted issues (${[...distinctIds].sort().join(', ')})`,
      });
      continue;
    }

    const reuseId = [...distinctIds][0];

    // Check books/ UUID ownership index (blocks #37-style moved-path collisions).
    const bookOwners = normalizedOwners.get(reuseId) || [];
    const otherBookOwners = bookOwners.filter((p) => p !== sourcePath);
    if (otherBookOwners.length > 0) {
      results.push({
        source_path: sourcePath,
        review_id: reuseId,
        disposition: 'quarantine',
        issue_numbers: reusable.map((r) => r.parsed.number).sort((a, b) => a - b),
        reason: `UUID ${reuseId} is already owned in books/ by ${otherBookOwners.join(', ')}`,
      });
      continue;
    }

    // Check if another active/trusted/blessed issue (including multi-block or
    // duplicate-key issues) for a different path also claims reuseId.
    const sameIdIssues = issuesByReviewId.get(reuseId) || [];
    const reusableNumbers = new Set(reusable.map((r) => r.parsed.number));
    const conflictingPathIssues = sameIdIssues.filter(
      (iss) => !reusableNumbers.has(iss.number)
    );
    if (conflictingPathIssues.length > 0) {
      const allNumbers = [
        ...new Set([...reusableNumbers, ...conflictingPathIssues.map((i) => i.number)]),
      ].sort((a, b) => a - b);
      results.push({
        source_path: sourcePath,
        review_id: reuseId,
        disposition: 'quarantine',
        issue_numbers: allNumbers,
        reason: `UUID ${reuseId} is also referenced by issue(s) for another path (${conflictingPathIssues
          .map((i) => `#${i.number}`)
          .join(', ')})`,
      });
      continue;
    }

    const chosen = chooseCanonicalIssue(reusable);
    const idx = results.length;
    results.push({
      source_path: sourcePath,
      review_id: reuseId,
      disposition: 'reuse',
      issue_number: chosen.parsed.number,
      issue_url: chosen.parsed.html_url,
      issue_state: chosen.parsed.state,
      issue_labels: chosen.parsed.labels,
      needs_label_repair: chosen.needsLabelRepair,
    });
    if (!reusedIdToIndexes.has(reuseId)) reusedIdToIndexes.set(reuseId, []);
    reusedIdToIndexes.get(reuseId).push(idx);
  }

  // Cross-candidate collision check: two candidates cannot reuse the same UUID.
  for (const [reuseId, indexes] of reusedIdToIndexes.entries()) {
    if (indexes.length <= 1) continue;
    const paths = indexes.map((i) => results[i].source_path);
    for (const idx of indexes) {
      const prev = results[idx];
      results[idx] = {
        source_path: prev.source_path,
        review_id: reuseId,
        disposition: 'quarantine',
        issue_numbers: [prev.issue_number].filter(Boolean),
        reason: `UUID ${reuseId} matched multiple missing notebooks in this run (${paths.join(', ')})`,
      };
    }
  }

  const quarantined = results.filter((r) => r.disposition === 'quarantine');
  const deferred = results.filter((r) => r.disposition === 'defer_pending_metadata');
  return { reconciled: results, quarantined, deferred, ignoredWarnings };
}

function buildReviewIssueBody(item) {
  return [
    '### Source path (relative to books/)',
    '',
    item.source_path,
    '',
    '### Notes',
    '',
    'Automatically opened by the detect-new-notebooks workflow.',
    ...(item.ci_skipped
      ? ['', 'This notebook is in .github/skip-notebooks.txt, so CI does not execute it.']
      : []),
    '',
    '',
    '<!-- nd-review',
    `review_id: ${item.review_id}`,
    `source_path: ${item.source_path}`,
    '-->',
  ].join('\n');
}

function buildWelcomeComment(item) {
  const safeSourcePath = item.source_path.replace(/`/g, '');
  return (
    `🎊 Congrats @${item.pr_author}! Your notebook ` +
    `\`${safeSourcePath}\` is now part of NeurodeskEDU! ` +
    `It's currently marked as unreviewed while it waits ` +
    `for peer review. Know anyone who'd be a good fit to ` +
    `review it? Someone familiar with the method or tooling ` +
    `used tends to work best. Drop a name (or a few) below, ` +
    `and @stebo85 will take it from there.`
  );
}

/**
 * Verify a live GitHub issue object carries exact identity, path, author trust,
 * valid labels array, conflict-free metadata, and eligible lifecycle state
 * before mutating or confirming.
 */
function verifyLiveIssueMatchesCandidate(
  issue,
  item,
  {
    expectedIssueNumber = item.issue_number || null,
    requireOpen = false,
    requireInitialQueuedOnly = false,
    requireEligibleLabel = true,
  } = {}
) {
  if (!issue || typeof issue !== 'object') {
    return { ok: false, error: 'missing issue payload' };
  }
  if (typeof issue.number !== 'number' || !Number.isInteger(issue.number) || issue.number <= 0) {
    return { ok: false, error: 'issue payload is missing a valid integer number' };
  }
  if (expectedIssueNumber !== null && issue.number !== expectedIssueNumber) {
    return {
      ok: false,
      error: `issue number mismatch (expected #${expectedIssueNumber}, got #${issue.number})`,
    };
  }
  if (typeof issue.body !== 'string') {
    return { ok: false, error: `issue #${issue.number} body is missing or non-string` };
  }

  const parsed = parseReviewIssue(issue);
  if (!parsed.has_valid_labels) {
    return { ok: false, error: `issue #${issue.number} has missing or malformed labels array` };
  }
  if (!parsed.trusted) {
    return {
      ok: false,
      error: `issue #${issue.number} has untrusted author_association "${parsed.author_association || 'MISSING'}"`,
    };
  }
  if (parsed.block_errors.length > 0 || parsed.has_path_conflict) {
    return {
      ok: false,
      error: `issue #${issue.number} has invalid or conflicting metadata (${parsed.block_errors.join('; ')})`,
    };
  }
  if (parsed.review_id !== item.review_id) {
    return {
      ok: false,
      error: `issue #${issue.number} review_id mismatch (expected ${item.review_id}, got ${parsed.review_id})`,
    };
  }
  if (parsed.block_source_path !== item.source_path) {
    return {
      ok: false,
      error: `issue #${issue.number} source_path mismatch (expected ${item.source_path}, got ${parsed.block_source_path})`,
    };
  }
  if (parsed.form_source_path !== null && parsed.form_source_path !== item.source_path) {
    return {
      ok: false,
      error: `issue #${issue.number} form source_path mismatch (expected ${item.source_path}, got ${parsed.form_source_path})`,
    };
  }

  if (requireOpen && parsed.state !== 'open') {
    return { ok: false, error: `issue #${issue.number} is ${parsed.state || 'unknown'}, expected open` };
  }
  if (requireInitialQueuedOnly) {
    const expectedQueuedLabel = initialQueuedLabelForPath(item.source_path);
    if (!parsed.labels_lower.includes(expectedQueuedLabel)) {
      return { ok: false, error: `issue #${issue.number} is missing required label ${expectedQueuedLabel}` };
    }
    if (parsed.has_higher_lifecycle_label) {
      return {
        ok: false,
        error: `issue #${issue.number} has unexpected lifecycle label(s) [${parsed.labels.join(', ')}] overriding ${expectedQueuedLabel}`,
      };
    }
  }
  if (requireEligibleLabel) {
    const eligible =
      (parsed.state === 'open' && parsed.has_open_eligible_label) ||
      (parsed.state === 'closed' && parsed.has_closed_eligible_label);
    if (!eligible) {
      return {
        ok: false,
        error: `issue #${issue.number} (state=${parsed.state}, labels=[${parsed.labels.join(', ')}]) is not in an eligible lifecycle state`,
      };
    }
  }

  return { ok: true, parsed };
}

async function fetchLiveIssue(github, { owner, repo, issueNumber, retries, retryDelayMs }) {
  const response = await withReadRetries(
    () =>
      github.rest.issues.get({
        owner,
        repo,
        issue_number: issueNumber,
      }),
    { retries, retryDelayMs }
  );
  if (!response || !response.data || typeof response.data !== 'object') {
    throw new Error(`issues.get returned malformed response for issue #${issueNumber}`);
  }
  return response.data;
}

/**
 * File new issues and live-verify reused issues before UUID injection.
 * Performs NO retries on write calls (issues.create, issues.addLabels) to
 * prevent duplicates on ambiguous timeouts. Uses confirmed-subset policy.
 */
async function fileReviewIssues({
  github,
  core,
  owner,
  repo,
  candidates,
  dryRun = false,
  delayMs = DEFAULT_CREATE_DELAY_MS,
  readRetries = DEFAULT_READ_RETRIES,
  readRetryDelayMs = DEFAULT_RETRY_DELAY_MS,
}) {
  if (dryRun) {
    throw new Error('Refusing to file review issues while dryRun is enabled');
  }

  const confirmed = [];
  const failed = [];
  const labelRepairs = [];

  for (const item of candidates) {
    if (item.disposition === 'reuse') {
      if (!REVIEW_ID_RE.test(item.review_id || '') || !item.issue_number) {
        failed.push({
          source_path: item.source_path,
          review_id: item.review_id || null,
          issue_number: item.issue_number || null,
          error: 'reuse candidate is missing a verified review_id or issue_number',
        });
        continue;
      }

      try {
        // Always re-fetch live state before confirming or mutating so an issue
        // closed or edited after reconcile can never confirm a stale UUID.
        const liveIssue = await fetchLiveIssue(github, {
          owner,
          repo,
          issueNumber: item.issue_number,
          retries: readRetries,
          retryDelayMs: readRetryDelayMs,
        });

        if (item.needs_label_repair) {
          const preCheck = verifyLiveIssueMatchesCandidate(liveIssue, item, {
            expectedIssueNumber: item.issue_number,
            requireOpen: true,
            requireInitialQueuedOnly: false,
            requireEligibleLabel: false,
          });
          if (!preCheck.ok) {
            core.warning(
              `Withholding UUID injection and skipping label repair for ${item.source_path}: ${preCheck.error}.`
            );
            failed.push({
              source_path: item.source_path,
              review_id: item.review_id,
              issue_number: item.issue_number,
              issue_url: liveIssue.html_url || item.issue_url || null,
              error: preCheck.error,
            });
            continue;
          }

          if (preCheck.parsed.has_open_eligible_label) {
            core.info(
              `Live re-check confirmed existing issue #${item.issue_number} for ${item.source_path} already has eligible label(s) [${preCheck.parsed.labels.join(', ')}].`
            );
            confirmed.push({
              source_path: item.source_path,
              review_id: item.review_id,
              issue_number: item.issue_number,
              issue_url: liveIssue.html_url || item.issue_url || null,
              action: 'reused',
            });
            continue;
          }

          // Additive label repair only (no retries on write).
          const repairLabel = initialQueuedLabelForPath(item.source_path);
          await github.rest.issues.addLabels({
            owner,
            repo,
            issue_number: item.issue_number,
            labels: [repairLabel],
          });

          const verifiedAfterRepair = await fetchLiveIssue(github, {
            owner,
            repo,
            issueNumber: item.issue_number,
            retries: readRetries,
            retryDelayMs: readRetryDelayMs,
          });
          const postCheck = verifyLiveIssueMatchesCandidate(verifiedAfterRepair, item, {
            expectedIssueNumber: item.issue_number,
            requireOpen: true,
            requireInitialQueuedOnly: true,
            requireEligibleLabel: true,
          });
          if (!postCheck.ok) {
            core.warning(
              `Withholding UUID injection for ${item.source_path}: post-repair verification failed (${postCheck.error}).`
            );
            failed.push({
              source_path: item.source_path,
              review_id: item.review_id,
              issue_number: item.issue_number,
              issue_url: verifiedAfterRepair.html_url || item.issue_url || null,
              error: postCheck.error,
            });
            continue;
          }

          labelRepairs.push({
            source_path: item.source_path,
            issue_number: item.issue_number,
            issue_url: verifiedAfterRepair.html_url || item.issue_url || null,
          });
          core.warning(
            `Repaired missing ${repairLabel} label on existing issue #${item.issue_number} for ${item.source_path}. ` +
              `Note: on-issue-opened.yml does not replay on addLabels, so the initialisation summary comment may be absent.`
          );
          confirmed.push({
            source_path: item.source_path,
            review_id: item.review_id,
            issue_number: item.issue_number,
            issue_url: verifiedAfterRepair.html_url || item.issue_url || null,
            action: 'reused_repaired_label',
          });
          continue;
        }

        const liveCheck = verifyLiveIssueMatchesCandidate(liveIssue, item, {
          expectedIssueNumber: item.issue_number,
          requireOpen: false,
          requireInitialQueuedOnly: false,
          requireEligibleLabel: true,
        });
        if (!liveCheck.ok) {
          core.warning(
            `Withholding UUID injection for ${item.source_path}: live re-check failed (${liveCheck.error}).`
          );
          failed.push({
            source_path: item.source_path,
            review_id: item.review_id,
            issue_number: item.issue_number,
            issue_url: liveIssue.html_url || item.issue_url || null,
            error: liveCheck.error,
          });
          continue;
        }

        core.info(
          `Live-verified existing issue #${item.issue_number} for ${item.source_path} — reusing UUID ${item.review_id}.`
        );
        confirmed.push({
          source_path: item.source_path,
          review_id: item.review_id,
          issue_number: item.issue_number,
          issue_url: liveIssue.html_url || item.issue_url || null,
          action: 'reused',
        });
      } catch (err) {
        core.warning(
          `Withholding UUID injection for ${item.source_path}: failed to verify/repair issue #${item.issue_number}: ${err.message}`
        );
        failed.push({
          source_path: item.source_path,
          review_id: item.review_id,
          issue_number: item.issue_number,
          issue_url: item.issue_url || null,
          error: `issue #${item.issue_number} verification/repair failed: ${err.message}`,
        });
      }
      continue;
    }

    if (item.disposition !== 'create_new') {
      failed.push({
        source_path: item.source_path,
        review_id: item.review_id || null,
        issue_number: null,
        error: `unexpected disposition "${item.disposition}" passed to file_issues`,
      });
      continue;
    }

    if (!REVIEW_ID_RE.test(item.review_id || '')) {
      failed.push({
        source_path: item.source_path,
        review_id: item.review_id || null,
        issue_number: null,
        error: 'create_new candidate has invalid review_id',
      });
      continue;
    }

    let createdIssue = null;
    const initialLabel = initialQueuedLabelForPath(item.source_path);
    try {
      const body = buildReviewIssueBody(item);
      const { data: issue } = await github.rest.issues.create({
        owner,
        repo,
        title: `Review: ${item.source_path}`,
        labels: [initialLabel],
        body,
      });
      createdIssue = issue;

      if (!issue || typeof issue.number !== 'number' || !Number.isInteger(issue.number) || issue.number <= 0) {
        throw new Error('issues.create did not return a valid issue number');
      }

      const createdNumber = issue.number;
      core.info(`Created issue #${createdNumber} for ${item.source_path}`);

      let verifiedIssue = issue;
      let labelRepaired = false;

      let check = verifyLiveIssueMatchesCandidate(verifiedIssue, item, {
        expectedIssueNumber: createdNumber,
        requireOpen: true,
        requireInitialQueuedOnly: true,
        requireEligibleLabel: true,
      });

      if (!check.ok) {
        verifiedIssue = await fetchLiveIssue(github, {
          owner,
          repo,
          issueNumber: createdNumber,
          retries: readRetries,
          retryDelayMs: readRetryDelayMs,
        });
        check = verifyLiveIssueMatchesCandidate(verifiedIssue, item, {
          expectedIssueNumber: createdNumber,
          requireOpen: true,
          requireInitialQueuedOnly: true,
          requireEligibleLabel: true,
        });

        // Repair ONLY when the live issue is open, trusted, matches createdNumber/UUID/path,
        // has a valid labels array, and carries NO lifecycle labels (i.e. GitHub silently
        // dropped the initial queued label).
        if (!check.ok) {
          const identityCheck = verifyLiveIssueMatchesCandidate(verifiedIssue, item, {
            expectedIssueNumber: createdNumber,
            requireOpen: true,
            requireInitialQueuedOnly: false,
            requireEligibleLabel: false,
          });
          if (identityCheck.ok && !identityCheck.parsed.has_open_eligible_label) {
            await github.rest.issues.addLabels({
              owner,
              repo,
              issue_number: createdNumber,
              labels: [initialLabel],
            });
            verifiedIssue = await fetchLiveIssue(github, {
              owner,
              repo,
              issueNumber: createdNumber,
              retries: readRetries,
              retryDelayMs: readRetryDelayMs,
            });
            check = verifyLiveIssueMatchesCandidate(verifiedIssue, item, {
              expectedIssueNumber: createdNumber,
              requireOpen: true,
              requireInitialQueuedOnly: true,
              requireEligibleLabel: true,
            });
            if (check.ok) {
              labelRepaired = true;
            }
          }
        }
      }

      if (!check.ok) {
        core.warning(
          `Withholding UUID injection for ${item.source_path}: created issue #${createdNumber} failed verification (${check.error}). ` +
            `Fix token permissions/metadata on #${createdNumber}, then re-run; reconcile will reuse #${createdNumber} without creating a duplicate.`
        );
        failed.push({
          source_path: item.source_path,
          review_id: item.review_id,
          issue_number: createdNumber,
          issue_url: verifiedIssue?.html_url || issue.html_url || null,
          error: check.error,
        });
        await sleep(delayMs);
        continue;
      }

      if (labelRepaired) {
        labelRepairs.push({
          source_path: item.source_path,
          issue_number: createdNumber,
          issue_url: verifiedIssue.html_url || issue.html_url || null,
        });
        core.warning(
          `GitHub dropped initial ${initialLabel} label on newly created issue #${createdNumber} for ${item.source_path}; ` +
            `repaired via addLabels. Note: on-issue-opened.yml does not replay on addLabels, so the initialisation summary comment will be absent.`
        );
      }

      confirmed.push({
        source_path: item.source_path,
        review_id: item.review_id,
        issue_number: createdNumber,
        issue_url: verifiedIssue.html_url || issue.html_url || null,
        action: labelRepaired ? 'created_repaired_label' : 'created',
      });

      // Best-effort welcome comment: never blocks confirmation/injection.
      if (item.pr_author) {
        try {
          await github.rest.issues.createComment({
            owner,
            repo,
            issue_number: createdNumber,
            body: buildWelcomeComment(item),
          });
          core.info(`Posted welcome comment on issue #${createdNumber} tagging @${item.pr_author}`);
        } catch (commentErr) {
          core.warning(
            `Welcome comment failed for issue #${createdNumber}: ${commentErr.message}`
          );
        }
      } else {
        core.info(`No PR author identified for ${item.source_path} — skipping welcome comment.`);
      }
    } catch (err) {
      const issueRef = createdIssue?.number ? ` (issue #${createdIssue.number})` : '';
      core.warning(
        `Failed to create/verify issue${issueRef} for ${item.source_path}: ${err.message}. ` +
          `Not retrying automatically to avoid duplicate issues; re-run will reconcile safely.`
      );
      failed.push({
        source_path: item.source_path,
        review_id: item.review_id,
        issue_number: createdIssue?.number || null,
        issue_url: createdIssue?.html_url || null,
        error: err.message,
      });
    }

    await sleep(delayMs);
  }

  return { confirmed, failed, labelRepairs };
}

/**
 * Paginated, fail-closed lookup for an open same-repo auto-inject PR targeting base.
 */
async function checkOpenInjectPr({
  github,
  owner,
  repo,
  base = 'main',
  maxPages = DEFAULT_MAX_PAGES,
  retries = DEFAULT_READ_RETRIES,
  retryDelayMs = DEFAULT_RETRY_DELAY_MS,
  allowedHost = getAllowedApiHost(),
}) {
  const expectedOwnerLower = owner.toLowerCase();
  const expectedFullName = `${owner}/${repo}`.toLowerCase();
  const matching = [];
  let page = 1;
  let prevHadNext = false;

  for (let pageCount = 0; pageCount < maxPages; pageCount++) {
    const response = await withReadRetries(
      () =>
        github.rest.pulls.list({
          owner,
          repo,
          state: 'open',
          base,
          per_page: 100,
          page,
        }),
      { retries, retryDelayMs }
    );

    if (!response || response.status !== 200) {
      throw new Error(
        `GitHub pulls.list returned unexpected HTTP status ${response?.status} on page ${page}`
      );
    }
    if (!Array.isArray(response.data)) {
      throw new Error(`GitHub pulls.list returned non-array payload on page ${page}`);
    }

    const linkHeader = getHeader(response.headers, 'link');
    const nextPage = parseLinkNextPage(linkHeader, page, allowedHost);

    if (response.data.length === 0) {
      if (nextPage !== null) {
        throw new Error(`Unexpected empty page ${page} with rel="next" in pulls.list`);
      }
      if (prevHadNext) {
        throw new Error(`Unexpected empty continuation page ${page} after previous rel="next" in pulls.list`);
      }
    }

    for (const pr of response.data) {
      if (!pr || typeof pr !== 'object') {
        throw new Error(`Malformed PR object on page ${page} of pulls.list`);
      }
      const headRef = pr.head?.ref;
      const baseRef = pr.base?.ref;
      if (typeof headRef !== 'string' || !headRef || typeof baseRef !== 'string' || !baseRef) {
        throw new Error(
          `PR #${pr.number ?? '?'} missing head.ref or base.ref in pulls.list response`
        );
      }
      if (!headRef.startsWith('review/auto-inject-')) {
        continue;
      }
      if (baseRef !== base) {
        continue;
      }

      const headRepoFullName = pr.head?.repo?.full_name;
      if (typeof headRepoFullName === 'string' && headRepoFullName) {
        if (headRepoFullName.toLowerCase() === expectedFullName) {
          matching.push({
            number: pr.number,
            url: pr.html_url || pr.url || '',
            head_ref: headRef,
          });
        }
        continue;
      }

      // If head.repo is null (e.g. deleted fork), BOTH head.label and
      // head.user.login must be present, agree on the same owner, and prove a
      // foreign owner; missing or contradictory metadata fails closed.
      const headLabel = typeof pr.head?.label === 'string' ? pr.head.label : '';
      const labelOwner = headLabel.includes(':') ? headLabel.split(':', 1)[0].trim().toLowerCase() : '';
      const headUser = typeof pr.head?.user?.login === 'string' ? pr.head.user.login.trim().toLowerCase() : '';
      const unambiguousForeign =
        Boolean(labelOwner) &&
        Boolean(headUser) &&
        labelOwner === headUser &&
        labelOwner !== expectedOwnerLower;
      if (!unambiguousForeign) {
        throw new Error(
          `PR #${pr.number ?? '?'} has head branch ${headRef} with missing or contradictory head.repo owner metadata`
        );
      }
    }

    if (nextPage === null) {
      matching.sort((a, b) => a.number - b.number);
      return {
        skip: matching.length > 0,
        existingPrs: matching,
      };
    }

    prevHadNext = true;
    page = nextPage;
  }

  throw new Error(`GitHub pulls.list exceeded ${maxPages} pages for ${owner}/${repo}`);
}

function writeJsonFile(filePath, data) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, JSON.stringify(data, null, 2) + '\n', 'utf-8');
}

function appendStepSummary(lines) {
  const summaryPath = process.env.GITHUB_STEP_SUMMARY;
  if (!summaryPath || lines.length === 0) return;
  fs.appendFileSync(summaryPath, lines.join('\n') + '\n', 'utf-8');
}

function escapeMarkdownCell(text) {
  return String(text ?? '')
    .replace(/`/g, '')
    .replace(/\|/g, '\\|')
    .replace(/\r?\n/g, ' ');
}

async function runReconcile({
  github,
  core,
  owner,
  repo,
  missingFile,
  ownersFile,
  outputFile,
  quarantinedFile,
  deferredFile,
  requireNonEmpty = true,
  nowMs = Date.now(),
}) {
  if (!missingFile || !fs.existsSync(missingFile)) {
    throw new Error(`Missing scan manifest file: ${missingFile}`);
  }
  if (!ownersFile || !fs.existsSync(ownersFile)) {
    throw new Error(`Missing UUID ownership manifest file: ${ownersFile}`);
  }
  const candidates = JSON.parse(fs.readFileSync(missingFile, 'utf-8'));
  const owners = JSON.parse(fs.readFileSync(ownersFile, 'utf-8'));
  if (!Array.isArray(candidates)) {
    throw new Error('Scan manifest must be a JSON array');
  }
  if (!owners || typeof owners !== 'object' || Array.isArray(owners)) {
    throw new Error('UUID ownership manifest must be a JSON object');
  }

  const issues = await listAllReviewIssues(github, { owner, repo, requireNonEmpty });
  core.info(`Loaded ${issues.length} non-PR review issue(s) from ${owner}/${repo}.`);

  const { reconciled, quarantined, deferred, ignoredWarnings } = reconcileCandidates({
    candidates,
    issues,
    owners,
    nowMs,
  });

  writeJsonFile(outputFile, reconciled);
  writeJsonFile(quarantinedFile, quarantined);
  writeJsonFile(deferredFile, deferred);

  for (const warning of ignoredWarnings) {
    core.warning(warning);
  }

  for (const item of reconciled) {
    if (item.disposition === 'reuse') {
      core.info(
        `Reusing UUID ${item.review_id} from issue #${item.issue_number} for ${item.source_path}` +
          (item.needs_label_repair
            ? ` (${initialQueuedLabelForPath(item.source_path)} label repair required)`
            : '')
      );
    } else if (item.disposition === 'create_new') {
      core.info(`No existing review issue for ${item.source_path} — will create new issue after CI gate.`);
    } else if (item.disposition === 'defer_pending_metadata') {
      core.warning(
        `Deferring ${item.source_path}: ${item.reason}. Will retry on next run once on-issue-opened.yml finishes.`
      );
    } else if (item.disposition === 'quarantine') {
      core.warning(
        `Quarantining ${item.source_path} (issues: ${(item.issue_numbers || [])
          .map((n) => `#${n}`)
          .join(', ') || 'none'}): ${item.reason}`
      );
    }
  }

  if (deferred.length > 0) {
    appendStepSummary([
      '',
      '### Deferred notebooks (pending review issue metadata)',
      '',
      'These notebooks already have a recent open queued (`review:queued` or `tutorial-review:queued`) issue whose `<!-- nd-review -->` metadata block has not been written yet. Neither an issue nor an `nd_review_id` was created; the next run will pick them up once initialization finishes (or quarantine them if initialization fails).',
      '',
      '| Notebook | Issues | Reason |',
      '|---|---|---|',
      ...deferred.map(
        (d) =>
          `| \`${escapeMarkdownCell(d.source_path)}\` | ${(d.issue_numbers || [])
            .map((n) => `#${n}`)
            .join(', ')} | ${escapeMarkdownCell(d.reason)} |`
      ),
    ]);
  }

  if (quarantined.length > 0) {
    appendStepSummary([
      '',
      '### Quarantined notebooks (manual reconciliation required)',
      '',
      'No review issue or `nd_review_id` was created for these notebooks due to metadata, trust, lifecycle, or UUID ownership conflicts:',
      '',
      '| Notebook | Issues | Reason |',
      '|---|---|---|',
      ...quarantined.map(
        (q) =>
          `| \`${escapeMarkdownCell(q.source_path)}\` | ${(q.issue_numbers || [])
            .map((n) => `#${n}`)
            .join(', ')} | ${escapeMarkdownCell(q.reason)} |`
      ),
    ]);
  }

  core.setOutput('reconciled_file', outputFile);
  core.setOutput('quarantined_file', quarantinedFile);
  core.setOutput('deferred_file', deferredFile);
  core.setOutput('quarantined_count', String(quarantined.length));
  core.setOutput('deferred_count', String(deferred.length));
}

async function runFileIssues({
  github,
  core,
  owner,
  repo,
  enrichedFile,
  confirmedFile,
  failedFile,
  dryRun = false,
  delayMs = DEFAULT_CREATE_DELAY_MS,
}) {
  if (!enrichedFile || !fs.existsSync(enrichedFile)) {
    throw new Error(`Missing enriched manifest file: ${enrichedFile}`);
  }
  const candidates = JSON.parse(fs.readFileSync(enrichedFile, 'utf-8'));
  if (!Array.isArray(candidates)) {
    throw new Error('Enriched manifest must be a JSON array');
  }
  const { confirmed, failed, labelRepairs } = await fileReviewIssues({
    github,
    core,
    owner,
    repo,
    candidates,
    dryRun,
    delayMs,
  });

  writeJsonFile(confirmedFile, confirmed);
  writeJsonFile(failedFile, failed);

  if (labelRepairs.length > 0) {
    appendStepSummary([
      '',
      '### Label repair notices',
      '',
      'An initial queued label (`review:queued` or `tutorial-review:queued`) was dropped on initial issue creation and repaired via `addLabels`. Because `on-issue-opened.yml` does not replay on `addLabels`, the automatic initialisation summary comment is absent on these issues:',
      '',
      ...labelRepairs.map(
        (r) => `- \`${escapeMarkdownCell(r.source_path)}\` → #${r.issue_number}`
      ),
    ]);
  }

  if (failed.length > 0) {
    appendStepSummary([
      '',
      '### Review issue filing failures (UUID injection withheld)',
      '',
      'These notebooks did not receive an `nd_review_id` because their review issue could not be created or live-verified with the expected identity, trust, and lifecycle state. Any other confirmed notebooks still proceeded.',
      '',
      '| Notebook | Issue | Error |',
      '|---|---|---|',
      ...failed.map(
        (f) =>
          `| \`${escapeMarkdownCell(f.source_path)}\` | ${
            f.issue_number ? `#${f.issue_number}` : 'none'
          } | ${escapeMarkdownCell(f.error)} |`
      ),
    ]);
  }

  core.setOutput('confirmed_file', confirmedFile);
  core.setOutput('failed_file', failedFile);
  core.setOutput('confirmed_count', String(confirmed.length));
  core.setOutput('failed_count', String(failed.length));
}

async function runCheckOpenInjectPr({ github, core, owner, repo, base = 'main' }) {
  const { skip, existingPrs } = await checkOpenInjectPr({ github, owner, repo, base });
  if (skip) {
    const primary = existingPrs[0];
    core.setOutput('skip', 'true');
    core.setOutput('existing_pr_url', primary.url);
    core.warning(
      `An auto-inject PR is already open (${primary.url}) — skipping UUID injection. ` +
        `Review issues have been verified/created, and the remaining notebooks will have NO review badge until that PR is merged and this workflow is re-run.`
    );
    appendStepSummary([
      '',
      '### Review ID injection skipped',
      '',
      `An auto-inject PR is already open: ${existingPrs.map((p) => p.url).join(', ')}`,
      '',
      'Review issues for confirmed notebooks are already in place. Merge the open auto-inject PR, then run this workflow manually (Actions > Detect new notebooks > Run workflow) so the remaining notebooks get their `nd_review_id`. Re-running this run would reuse its old checkout.',
    ]);
  } else {
    core.setOutput('skip', 'false');
    core.setOutput('existing_pr_url', '');
  }
}

module.exports = {
  REVIEW_ID_RE,
  TRUSTED_AUTHORS,
  REGISTRY_BLESSED_LABELS,
  CLOSED_ELIGIBLE_LABELS,
  OPEN_ELIGIBLE_LABELS,
  DEFAULT_PENDING_METADATA_WINDOW_MS,
  parseLinkNextPage,
  isValidSourcePath,
  normalizeSourcePath,
  parseNdReviewBlocks,
  parseFormSourcePath,
  parseReviewIssue,
  verifyLiveIssueMatchesCandidate,
  listAllReviewIssues,
  reconcileCandidates,
  fileReviewIssues,
  checkOpenInjectPr,
  runReconcile,
  runFileIssues,
  runCheckOpenInjectPr,
};
