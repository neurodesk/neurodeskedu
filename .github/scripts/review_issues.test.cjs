'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const {
  parseLinkNextPage,
  parseReviewIssue,
  listAllReviewIssues,
  reconcileCandidates,
  fileReviewIssues,
  checkOpenInjectPr,
  runReconcile,
  runFileIssues,
  runCheckOpenInjectPr,
} = require('./review_issues.cjs');

const UUID_1 = '11111111-1111-4111-8111-111111111111';
const UUID_2 = '22222222-2222-4222-8222-222222222222';
const UUID_3 = '33333333-3333-4333-8333-333333333333';
const UUID_4 = '44444444-4444-4444-8444-444444444444';
const NOW_MS = Date.parse('2026-12-22T12:00:00Z');
const RECENT_ISO = '2026-12-22T11:55:00Z'; // 5 minutes ago
const STALE_ISO = '2026-12-22T10:00:00Z'; // 2 hours ago

function makeCore() {
  const logs = { info: [], warning: [], outputs: {} };
  return {
    logs,
    info: (msg) => logs.info.push(msg),
    warning: (msg) => logs.warning.push(msg),
    setOutput: (k, v) => {
      logs.outputs[k] = v;
    },
  };
}

function makeIssue(number, opts = {}) {
  const {
    state = 'open',
    labels = ['review:queued'],
    author_association = 'MEMBER',
    created_at = RECENT_ISO,
    review_id = `review-id-${number}`,
    source_path = `examples/nb_${number}.ipynb`,
    form_path = source_path,
    includeBlock = true,
    includeForm = true,
    rawBody = null,
    pull_request = undefined,
  } = opts;

  let body = rawBody;
  if (body === null) {
    const parts = [];
    if (includeForm && form_path !== null) {
      parts.push('### Source path (relative to books/)', '', form_path, '');
    }
    if (includeBlock) {
      parts.push(
        '<!-- nd-review',
        ...(review_id !== null ? [`review_id: ${review_id}`] : []),
        ...(source_path !== null ? [`source_path: ${source_path}`] : []),
        '-->'
      );
    }
    body = parts.join('\n');
  }

  const issue = {
    number,
    state,
    created_at,
    html_url: `https://github.com/neurodesk/neurodeskedu-reviews/issues/${number}`,
    author_association,
    labels: labels.map((name) => ({ name })),
    body,
  };
  if (pull_request !== undefined) issue.pull_request = pull_request;
  return issue;
}

// ---------------------------------------------------------------------------
// Pagination tests (fail-closed)
// ---------------------------------------------------------------------------

test('listAllReviewIssues: fails closed on page-2 API error', async () => {
  let calls = 0;
  const github = {
    rest: {
      issues: {
        listForRepo: async ({ page }) => {
          calls++;
          if (page === 1) {
            return {
              status: 200,
              headers: {
                link: '<https://api.github.com/repos/o/r/issues?state=all&per_page=100&page=2>; rel="next"',
              },
              data: [makeIssue(1)],
            };
          }
          const err = new Error('Forbidden');
          err.status = 403;
          throw err;
        },
      },
    },
  };

  await assert.rejects(
    () => listAllReviewIssues(github, { owner: 'o', repo: 'r', retryDelayMs: 0 }),
    /Forbidden/
  );
  assert.equal(calls, 2);
});

test('listAllReviewIssues: fails closed on HTTP 409 continuation without retrying', async () => {
  let calls = 0;
  const github = {
    rest: {
      issues: {
        listForRepo: async ({ page }) => {
          calls++;
          if (page === 1) {
            return {
              status: 200,
              headers: {
                link: '<https://api.github.com/repos/o/r/issues?state=all&per_page=100&page=2>; rel="next"',
              },
              data: [makeIssue(1)],
            };
          }
          return { status: 409, headers: {}, data: [] };
        },
      },
    },
  };

  await assert.rejects(
    () => listAllReviewIssues(github, { owner: 'o', repo: 'r', retryDelayMs: 0 }),
    /HTTP status 409/
  );
  assert.equal(calls, 2);
});

test('listAllReviewIssues: fails closed on empty continuation after rel="next"', async () => {
  const github = {
    rest: {
      issues: {
        listForRepo: async ({ page }) => {
          if (page === 1) {
            return {
              status: 200,
              headers: {
                link: '<https://api.github.com/repos/o/r/issues?state=all&per_page=100&page=2>; rel="next"',
              },
              data: [makeIssue(1)],
            };
          }
          return { status: 200, headers: {}, data: [] };
        },
      },
    },
  };

  await assert.rejects(
    () => listAllReviewIssues(github, { owner: 'o', repo: 'r', retryDelayMs: 0 }),
    /empty continuation page 2/i
  );
});

test('listAllReviewIssues: fails closed on empty production issue list', async () => {
  const github = {
    rest: {
      issues: {
        listForRepo: async () => ({ status: 200, headers: {}, data: [] }),
      },
    },
  };

  await assert.rejects(
    () => listAllReviewIssues(github, { owner: 'o', repo: 'r', retryDelayMs: 0 }),
    /empty review issue list/i
  );
});

test('listAllReviewIssues: continues across PR-only page and deduplicates reordered issues', async () => {
  const github = {
    rest: {
      issues: {
        listForRepo: async ({ page }) => {
          if (page === 1) {
            return {
              status: 200,
              headers: {
                link: '<https://api.github.com/repos/o/r/issues?page=2>; rel="next"',
              },
              data: [makeIssue(100, { pull_request: {} }), makeIssue(101, { pull_request: {} })],
            };
          }
          if (page === 2) {
            return {
              status: 200,
              headers: {
                link: '<https://api.github.com/repos/o/r/issues?page=3>; rel="next"',
              },
              data: [makeIssue(5), makeIssue(2)],
            };
          }
          return {
            status: 200,
            headers: {},
            data: [makeIssue(2), makeIssue(9), makeIssue(102, { pull_request: {} })],
          };
        },
      },
    },
  };

  const issues = await listAllReviewIssues(github, { owner: 'o', repo: 'r', retryDelayMs: 0 });
  assert.deepEqual(
    issues.map((i) => i.number),
    [2, 5, 9]
  );
});

test('parseLinkNextPage: fails closed on malformed, unterminated, or cross-host next links', () => {
  assert.equal(
    parseLinkNextPage('<https://api.github.com/repos/o/r/issues?page=2>; rel=next', 1, 'api.github.com'),
    2
  );
  assert.throws(
    () => parseLinkNextPage('<https://api.github.com/repos/o/r/issues?page=2>; rel="next', 1, 'api.github.com'),
    /Unterminated bracket or quote/
  );
  assert.throws(
    () => parseLinkNextPage('https://api.github.com/repos/o/r/issues?page=2; rel="next"', 1, 'api.github.com'),
    /Malformed GitHub pagination Link/
  );
  assert.throws(
    () => parseLinkNextPage('broken rel=next garbage', 1, 'api.github.com'),
    /Malformed GitHub/
  );
  assert.throws(
    () => parseLinkNextPage('<https://evil.example/issues?page=2>; rel="next"', 1, 'api.github.com'),
    /Unexpected GitHub pagination host/
  );
});

test('listAllReviewIssues: retries transient 503 on read and rejects cross-host Link', async () => {
  let attempts = 0;
  const github = {
    rest: {
      issues: {
        listForRepo: async () => {
          attempts++;
          if (attempts === 1) {
            const err = new Error('Service Unavailable');
            err.status = 503;
            throw err;
          }
          return {
            status: 200,
            headers: { link: '<https://evil.example/issues?page=2>; rel="next"' },
            data: [makeIssue(1)],
          };
        },
      },
    },
  };

  await assert.rejects(
    () => listAllReviewIssues(github, { owner: 'o', repo: 'r', retryDelayMs: 0 }),
    /Unexpected GitHub pagination host/
  );
  assert.equal(attempts, 2);
});

// ---------------------------------------------------------------------------
// Parser & reconciliation disposition tests
// ---------------------------------------------------------------------------

test('parseReviewIssue: handles CRLF, backticks, ./ and books/ prefixes cleanly', () => {
  const iss = makeIssue(12, {
    rawBody: [
      '### Source path (relative to books/)',
      '',
      '`books/./examples/foo.ipynb`',
      '',
      '<!-- nd-review',
      `review_id: ${UUID_1}`,
      'source_path: examples/foo.ipynb',
      '-->',
    ].join('\r\n'),
  });
  const parsed = parseReviewIssue(iss);
  assert.equal(parsed.review_id, UUID_1);
  assert.equal(parsed.block_source_path, 'examples/foo.ipynb');
  assert.equal(parsed.form_source_path, 'examples/foo.ipynb');
  assert.equal(parsed.has_path_conflict, false);
  assert.deepEqual(parsed.block_errors, []);
});

test('parseReviewIssue: flags shadowing/multi-block, non-canonical headers, casing, missing block source_path, and U+2028 splits', () => {
  const shadowed = parseReviewIssue(
    makeIssue(13, {
      rawBody: `<!-- nd-review-checklist -->\n<!-- nd-review\nreview_id: ${UUID_1}\nsource_path: examples/a.ipynb\n-->`,
    })
  );
  assert.ok(shadowed.block_errors.some((e) => /multiple <!-- nd-review/i.test(e)));
  assert.ok(shadowed.all_review_ids.has(UUID_1));

  const whitespaceShadow = parseReviewIssue(
    makeIssue(15, {
      rawBody: `<!-- nd-review checklist -->\n<!-- nd-review\nreview_id: ${UUID_1}\nsource_path: examples/a.ipynb\n-->`,
    })
  );
  assert.ok(whitespaceShadow.block_errors.some((e) => /multiple <!-- nd-review/i.test(e)));
  assert.equal(whitespaceShadow.review_id, null);

  const nonCanonicalWithUuid = parseReviewIssue(
    makeIssue(16, {
      rawBody: `<!-- nd-review-v2\nreview_id: ${UUID_1}\nsource_path: examples/b.ipynb\n-->`,
    })
  );
  assert.ok(nonCanonicalWithUuid.block_errors.some((e) => /non-canonical/i.test(e)));
  assert.ok(nonCanonicalWithUuid.all_review_ids.has(UUID_1));

  const missingPathBlock = parseReviewIssue(
    makeIssue(17, {
      source_path: null,
      form_path: 'examples/a.ipynb',
      review_id: UUID_1,
    })
  );
  assert.ok(missingPathBlock.block_errors.some((e) => /missing a valid source_path/i.test(e)));

  const u2028Body = parseReviewIssue(
    makeIssue(18, {
      rawBody: `<!-- nd-review\nreview_id: ${UUID_1}\u2028review_id: ${UUID_2}\nsource_path: examples/a.ipynb\n-->`,
    })
  );
  assert.ok(u2028Body.block_errors.some((e) => /conflicting keys/i.test(e)));
  assert.ok(u2028Body.all_review_ids.has(UUID_1) && u2028Body.all_review_ids.has(UUID_2));

  const badCase = parseReviewIssue(
    makeIssue(14, {
      rawBody: `<!-- nd-review\nReview_ID: ${UUID_1}\nsource_path: examples/a.ipynb\n-->`,
    })
  );
  assert.ok(badCase.block_errors.some((e) => /non-canonical key casing/i.test(e)));
  assert.equal(badCase.review_id, null);

  // Stray U+FEFF BOM next to review_id must NOT be silently trimmed (Python str.strip does not strip U+FEFF)
  const bomId = parseReviewIssue(
    makeIssue(19, {
      rawBody: `<!-- nd-review\nreview_id: \ufeff${UUID_1}\nsource_path: examples/a.ipynb\n-->`,
    })
  );
  assert.ok(bomId.block_errors.some((e) => /invalid review_id/i.test(e)));
  assert.equal(bomId.review_id, null);
});

test('reconcileCandidates: defers recent open review:queued issue without block (trusted or untrusted alone), quarantines stale/unlabeled or trusted pending + eligible', () => {
  const issues = [
    makeIssue(64, {
      state: 'open',
      labels: ['review:queued'],
      created_at: RECENT_ISO,
      includeBlock: false,
      form_path: 'examples/recent.ipynb',
    }),
    makeIssue(65, {
      state: 'open',
      labels: ['review:queued'],
      created_at: STALE_ISO,
      includeBlock: false,
      form_path: 'examples/stale.ipynb',
    }),
    makeIssue(66, {
      state: 'open',
      labels: [],
      created_at: RECENT_ISO,
      includeBlock: false,
      form_path: 'examples/unlabeled.ipynb',
    }),
    makeIssue(67, {
      state: 'open',
      labels: ['review:queued'],
      author_association: 'NONE',
      created_at: RECENT_ISO,
      includeBlock: false,
      form_path: 'examples/untrusted_recent.ipynb',
    }),
    makeIssue(68, {
      state: 'open',
      labels: ['review:queued'],
      author_association: 'MEMBER',
      review_id: UUID_1,
      source_path: 'examples/trusted_ambig.ipynb',
    }),
    makeIssue(69, {
      state: 'open',
      labels: ['review:queued'],
      author_association: 'MEMBER',
      created_at: RECENT_ISO,
      includeBlock: false,
      form_path: 'examples/trusted_ambig.ipynb',
    }),
  ];
  const { reconciled, quarantined, deferred } = reconcileCandidates({
    candidates: [
      { source_path: 'examples/recent.ipynb', review_id: UUID_1 },
      { source_path: 'examples/stale.ipynb', review_id: UUID_2 },
      { source_path: 'examples/unlabeled.ipynb', review_id: UUID_3 },
      { source_path: 'examples/untrusted_recent.ipynb', review_id: UUID_4 },
      { source_path: 'examples/trusted_ambig.ipynb', review_id: UUID_4 },
    ],
    issues,
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(reconciled[0].disposition, 'defer_pending_metadata');
  assert.deepEqual(reconciled[0].issue_numbers, [64]);
  assert.equal(reconciled[1].disposition, 'quarantine');
  assert.equal(reconciled[2].disposition, 'quarantine');
  assert.equal(reconciled[3].disposition, 'defer_pending_metadata');
  assert.deepEqual(reconciled[3].issue_numbers, [67]);
  assert.equal(reconciled[4].disposition, 'quarantine');
  assert.equal(deferred.length, 2);
  assert.equal(quarantined.length, 3);
});

test('reconcileCandidates: quarantines conflicting form/block paths and missing-extension form variants', () => {
  const issues = [
    makeIssue(70, {
      state: 'open',
      labels: ['review:queued'],
      review_id: UUID_2,
      source_path: 'examples/a.ipynb',
      form_path: 'examples/b.ipynb',
    }),
    makeIssue(71, {
      state: 'open',
      labels: ['review:queued'],
      includeBlock: false,
      form_path: 'examples/no_ext',
    }),
  ];
  const { reconciled, quarantined } = reconcileCandidates({
    candidates: [
      { source_path: 'examples/a.ipynb', review_id: UUID_1 },
      { source_path: 'examples/b.ipynb', review_id: UUID_3 },
      { source_path: 'examples/no_ext.ipynb', review_id: UUID_4 },
    ],
    issues,
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(reconciled[0].disposition, 'quarantine');
  assert.equal(reconciled[1].disposition, 'quarantine');
  assert.equal(reconciled[2].disposition, 'quarantine');
  assert.equal(quarantined.length, 3);
  assert.match(reconciled[0].reason, /conflicting form\/block source_path/);
  assert.match(reconciled[2].reason, /without \.ipynb extension/);
});

test('reconcileCandidates: quarantines moved-path UUID ownership collision (#37-style, incl. spaces in owner path)', () => {
  const issues = [
    makeIssue(37, {
      state: 'open',
      labels: ['tutorial-review:queued'],
      review_id: UUID_2,
      source_path: 'examples/workflows/RISE_slideshow.ipynb',
    }),
  ];
  const owners = {
    [UUID_2]: ['tutorials/about neurodesk/RISE_slideshow.md'],
  };
  const { reconciled, quarantined } = reconcileCandidates({
    candidates: [{ source_path: 'examples/workflows/RISE_slideshow.ipynb', review_id: UUID_1 }],
    issues,
    owners,
    nowMs: NOW_MS,
  });
  assert.equal(reconciled[0].disposition, 'quarantine');
  assert.equal(quarantined.length, 1);
  assert.match(reconciled[0].reason, /already owned in books\/ by tutorials\/about neurodesk\/RISE_slideshow\.md/);
});

test('reconcileCandidates: quarantines untrusted author even with reviewed, review:in-progress, or tutorial-review:queued', () => {
  const issues = [
    makeIssue(101, {
      state: 'closed',
      labels: ['reviewed'],
      author_association: 'NONE',
      review_id: UUID_1,
      source_path: 'examples/spoof_reviewed.ipynb',
    }),
    makeIssue(102, {
      state: 'open',
      labels: ['review:in-progress'],
      author_association: 'CONTRIBUTOR',
      review_id: UUID_2,
      source_path: 'examples/spoof_inprog.ipynb',
    }),
    makeIssue(103, {
      state: 'open',
      labels: ['tutorial-review:queued'],
      author_association: 'NONE',
      review_id: UUID_3,
      source_path: 'examples/spoof_tutorial.ipynb',
    }),
  ];
  const { reconciled, quarantined } = reconcileCandidates({
    candidates: [
      { source_path: 'examples/spoof_reviewed.ipynb', review_id: UUID_4 },
      { source_path: 'examples/spoof_inprog.ipynb', review_id: UUID_4 },
      { source_path: 'examples/spoof_tutorial.ipynb', review_id: UUID_4 },
    ],
    issues,
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(quarantined.length, 3);
  for (const r of reconciled) {
    assert.equal(r.disposition, 'quarantine');
    assert.match(r.reason, /untrusted/i);
  }
});

test('reconcileCandidates: trusted eligible issue is not blocked by malformed closed duplicate, untrusted blockless pending, or untrusted spam', () => {
  const issues = [
    makeIssue(50, {
      state: 'open',
      labels: ['review:queued'],
      author_association: 'MEMBER',
      review_id: UUID_1,
      source_path: 'examples/valid.ipynb',
    }),
    makeIssue(49, {
      state: 'closed',
      labels: ['review:queued'],
      author_association: 'MEMBER',
      review_id: 'BAD!', // malformed closed-unreviewed duplicate
      source_path: 'examples/valid.ipynb',
    }),
    makeIssue(87, {
      state: 'open',
      labels: ['review:queued'],
      author_association: 'NONE',
      created_at: RECENT_ISO,
      includeBlock: false, // recent untrusted blockless form submission
      form_path: 'examples/valid.ipynb',
    }),
    makeIssue(88, {
      state: 'open',
      labels: ['tutorial-review:queued'],
      author_association: 'NONE',
      review_id: UUID_2,
      source_path: 'examples/valid.ipynb',
    }),
    makeIssue(89, {
      state: 'open',
      labels: ['review:queued'],
      author_association: 'NONE',
      review_id: UUID_1, // untrusted spam on another path copying UUID_1
      source_path: 'examples/spam.ipynb',
    }),
  ];
  const { reconciled, quarantined, ignoredWarnings } = reconcileCandidates({
    candidates: [{ source_path: 'examples/valid.ipynb', review_id: UUID_3 }],
    issues,
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(quarantined.length, 0);
  assert.equal(reconciled[0].disposition, 'reuse');
  assert.equal(reconciled[0].issue_number, 50);
  assert.equal(reconciled[0].review_id, UUID_1);
  assert.equal(ignoredWarnings.length, 1);
});

test('reconcileCandidates: quarantines closed-unreviewed collision (#49-style) when no eligible issue exists', () => {
  const issues = [
    makeIssue(49, {
      state: 'closed',
      labels: ['review:queued'],
      review_id: UUID_2,
      source_path: 'tutorials/neurodesk_workflows/accessing_neurodesk_tools.ipynb',
    }),
  ];
  const { reconciled, quarantined } = reconcileCandidates({
    candidates: [
      {
        source_path: 'tutorials/neurodesk_workflows/accessing_neurodesk_tools.ipynb',
        review_id: UUID_1,
      },
    ],
    issues,
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(reconciled[0].disposition, 'quarantine');
  assert.equal(quarantined.length, 1);
  assert.deepEqual(reconciled[0].issue_numbers, [49]);
});

test('reconcileCandidates: indexes all UUIDs in multi-block, duplicate-key, and non-canonical issues so collisions never disappear', () => {
  const cases = [
    // Two separate blocks
    [
      '<!-- nd-review',
      `review_id: ${UUID_1}`,
      'source_path: examples/b.ipynb',
      '-->',
      '<!-- nd-review',
      `review_id: ${UUID_2}`,
      'source_path: examples/b.ipynb',
      '-->',
    ].join('\n'),
    // Consecutive duplicate review_id lines inside one block (UUID_1 before UUID_2)
    [
      '<!-- nd-review',
      `review_id: ${UUID_1}`,
      `review_id: ${UUID_2}`,
      'source_path: examples/b.ipynb',
      '-->',
    ].join('\n'),
    // Non-canonical header carrying a registry-visible UUID
    [
      '<!-- nd-review-v2',
      `review_id: ${UUID_1}`,
      'source_path: examples/b.ipynb',
      '-->',
    ].join('\n'),
  ];

  for (const rawBody of cases) {
    const issues = [
      makeIssue(10, {
        state: 'open',
        labels: ['review:queued'],
        author_association: 'MEMBER',
        review_id: UUID_1,
        source_path: 'examples/a.ipynb',
      }),
      makeIssue(11, {
        state: 'open',
        labels: ['review:queued'],
        author_association: 'MEMBER',
        rawBody,
      }),
    ];
    const { reconciled, quarantined } = reconcileCandidates({
      candidates: [{ source_path: 'examples/a.ipynb', review_id: UUID_3 }],
      issues,
      owners: {},
      nowMs: NOW_MS,
    });
    assert.equal(reconciled[0].disposition, 'quarantine');
    assert.equal(quarantined.length, 1);
    assert.deepEqual(reconciled[0].issue_numbers, [10, 11]);
  }
});

test('reconcileCandidates: quarantines two missing candidates resolving to the same UUID', () => {
  const issues = [
    makeIssue(75, {
      state: 'open',
      labels: ['review:queued'],
      review_id: UUID_1,
      source_path: 'examples/one.ipynb',
    }),
  ];
  // Simulate a bug/edge case where the same source_path appears twice in candidates
  const { reconciled, quarantined } = reconcileCandidates({
    candidates: [
      { source_path: 'examples/one.ipynb', review_id: UUID_2 },
      { source_path: 'examples/one.ipynb', review_id: UUID_3 },
    ],
    issues,
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(quarantined.length, 2);
  assert.equal(reconciled[0].disposition, 'quarantine');
  assert.equal(reconciled[1].disposition, 'quarantine');
});

test('reconcileCandidates: preserves trusted tutorial-review:queued and closed reviewed issues for reuse', () => {
  const issues = [
    makeIssue(52, {
      state: 'open',
      labels: ['tutorial-review:queued'],
      author_association: 'MEMBER',
      review_id: UUID_1,
      source_path: 'tutorials/about_neurodesk/accessing_neurodesk_tools.ipynb',
    }),
    makeIssue(56, {
      state: 'closed',
      labels: ['reviewed'],
      author_association: 'MEMBER',
      review_id: UUID_2,
      source_path: 'examples/workflows/container_paths_neurodesk.ipynb',
    }),
    makeIssue(46, {
      state: 'closed',
      labels: [],
      includeBlock: false,
      includeForm: false,
      rawBody: 'Meta discussion issue',
    }),
  ];
  const { reconciled, quarantined, deferred } = reconcileCandidates({
    candidates: [
      { source_path: 'tutorials/about_neurodesk/accessing_neurodesk_tools.ipynb', review_id: UUID_3 },
      { source_path: 'examples/workflows/container_paths_neurodesk.ipynb', review_id: UUID_4 },
      { source_path: 'examples/brand_new.ipynb', review_id: UUID_3 },
    ],
    issues,
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(quarantined.length, 0);
  assert.equal(deferred.length, 0);
  assert.equal(reconciled[0].disposition, 'reuse');
  assert.equal(reconciled[0].review_id, UUID_1);
  assert.deepEqual(reconciled[0].issue_labels, ['tutorial-review:queued']);
  assert.equal(reconciled[0].needs_label_repair, false);
  assert.equal(reconciled[1].disposition, 'reuse');
  assert.equal(reconciled[1].review_id, UUID_2);
  assert.equal(reconciled[2].disposition, 'create_new');
  assert.equal(reconciled[2].review_id, UUID_3);
});

// ---------------------------------------------------------------------------
// Filing, live re-verification, label-drop repair & no-retry tests
// ---------------------------------------------------------------------------

test('fileReviewIssues: rejects created issue with null body, wrong path, closed state, untrusted author, wrong refetch number, missing labels, or stale label', async () => {
  const cases = [
    { name: 'null body', patch: { body: null } },
    {
      name: 'wrong source_path',
      patch: {
        body: `<!-- nd-review\nreview_id: ${UUID_1}\nsource_path: examples/other.ipynb\n-->`,
      },
    },
    { name: 'closed state', patch: { state: 'closed' } },
    { name: 'untrusted author', patch: { author_association: 'NONE' } },
    { name: 'missing labels array', patch: { labels: null } },
    { name: 'blank string label entry', patch: { labels: [''] } },
    { name: 'blank object label entry', patch: { labels: [{ name: '   ' }] } },
    { name: 'conflicting stale label', patch: { labels: [{ name: 'review:stale' }] } },
    { name: 'queued plus stale label', patch: { labels: [{ name: 'review:queued' }, { name: 'review:stale' }] } },
    { name: 'mismatched refetch number', createPatch: { labels: [] }, getPatch: { number: 999 } },
  ];

  for (const tc of cases) {
    const core = makeCore();
    let addLabelsCalled = false;
    const baseIssue = (body, extra) => ({
      number: 300,
      state: 'open',
      author_association: 'MEMBER',
      html_url: 'https://github.com/o/r/issues/300',
      body,
      labels: [{ name: 'review:queued' }],
      ...(tc.patch || {}),
      ...(extra || {}),
    });
    const github = {
      rest: {
        issues: {
          create: async (params) => ({ data: baseIssue(params.body, tc.createPatch) }),
          get: async () => ({
            data: baseIssue(
              `<!-- nd-review\nreview_id: ${UUID_1}\nsource_path: examples/a.ipynb\n-->`,
              tc.getPatch
            ),
          }),
          addLabels: async () => {
            addLabelsCalled = true;
          },
        },
      },
    };

    const res = await fileReviewIssues({
      github,
      core,
      owner: 'o',
      repo: 'r',
      delayMs: 0,
      readRetryDelayMs: 0,
      candidates: [{ source_path: 'examples/a.ipynb', review_id: UUID_1, disposition: 'create_new' }],
    });
    assert.equal(res.confirmed.length, 0, `case ${tc.name} must NOT confirm`);
    assert.equal(res.failed.length, 1, `case ${tc.name} must record failure`);
    assert.equal(addLabelsCalled, false, `case ${tc.name} must NOT call addLabels`);
  }
});

test('fileReviewIssues: live re-check rejects reuse & label-repair when issue closed or retargeted since reconcile', async () => {
  // Case 1: needs_label_repair issue closed and UUID changed X -> Y before repair
  const core1 = makeCore();
  let addLabelsCalled = false;
  const github1 = {
    rest: {
      issues: {
        get: async () => ({
          data: makeIssue(202, {
            state: 'closed',
            labels: [],
            review_id: UUID_2, // changed from UUID_1!
            source_path: 'examples/a.ipynb',
          }),
        }),
        addLabels: async () => {
          addLabelsCalled = true;
          return { data: [{ name: 'review:queued' }] };
        },
      },
    },
  };
  const res1 = await fileReviewIssues({
    github: github1,
    core: core1,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      {
        source_path: 'examples/a.ipynb',
        review_id: UUID_1,
        disposition: 'reuse',
        issue_number: 202,
        issue_labels: [],
        needs_label_repair: true,
      },
    ],
  });
  assert.equal(addLabelsCalled, false);
  assert.equal(res1.confirmed.length, 0);
  assert.equal(res1.failed.length, 1);

  // Case 2: normal reuse issue closed unreviewed between reconcile and filing
  const core2 = makeCore();
  const github2 = {
    rest: {
      issues: {
        get: async () => ({
          data: makeIssue(52, {
            state: 'closed',
            labels: ['review:queued'],
            review_id: UUID_1,
            source_path: 'examples/a.ipynb',
          }),
        }),
      },
    },
  };
  const res2 = await fileReviewIssues({
    github: github2,
    core: core2,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      {
        source_path: 'examples/a.ipynb',
        review_id: UUID_1,
        disposition: 'reuse',
        issue_number: 52,
        issue_labels: ['review:queued'],
        needs_label_repair: false,
      },
    ],
  });
  assert.equal(res2.confirmed.length, 0);
  assert.equal(res2.failed.length, 1);
});

test('fileReviewIssues: partial 2-of-3 creates confirm the 2 and withhold the failed 1 without retrying timeout', async () => {
  const core = makeCore();
  const createCalls = [];
  const commentCalls = [];
  const github = {
    rest: {
      issues: {
        create: async (params) => {
          createCalls.push(params.title);
          if (params.title.includes('bad.ipynb')) {
            throw new Error('Request timed out');
          }
          const num = createCalls.length + 100;
          return {
            data: {
              number: num,
              state: 'open',
              author_association: 'MEMBER',
              html_url: `https://github.com/o/r/issues/${num}`,
              body: params.body,
              labels: [{ name: 'review:queued' }],
            },
          };
        },
        createComment: async (params) => {
          commentCalls.push(params);
          return { data: { id: 1 } };
        },
      },
    },
  };

  const result = await fileReviewIssues({
    github,
    core,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      { source_path: 'examples/good1.ipynb', review_id: UUID_1, disposition: 'create_new', pr_author: 'alice' },
      { source_path: 'examples/bad.ipynb', review_id: UUID_2, disposition: 'create_new', pr_author: 'bob' },
      { source_path: 'examples/good2.ipynb', review_id: UUID_3, disposition: 'create_new', pr_author: null },
    ],
  });

  assert.deepEqual(createCalls, [
    'Review: examples/good1.ipynb',
    'Review: examples/bad.ipynb',
    'Review: examples/good2.ipynb',
  ]);
  assert.deepEqual(
    result.confirmed.map((c) => c.source_path),
    ['examples/good1.ipynb', 'examples/good2.ipynb']
  );
  assert.equal(result.failed.length, 1);
  assert.equal(result.failed[0].source_path, 'examples/bad.ipynb');
  assert.equal(commentCalls.length, 1);
  assert.match(commentCalls[0].body, /@alice/);
});

test('fileReviewIssues: dropped review:queued label repaired via addLabels confirms after live re-fetch', async () => {
  const core = makeCore();
  let addLabelsCalls = 0;
  let repaired = false;
  let createdBody = '';
  const github = {
    rest: {
      issues: {
        create: async (params) => {
          createdBody = params.body;
          return {
            data: {
              number: 201,
              state: 'open',
              author_association: 'MEMBER',
              html_url: 'https://github.com/o/r/issues/201',
              body: params.body,
              labels: [], // silently dropped
            },
          };
        },
        get: async () => ({
          data: {
            number: 201,
            state: 'open',
            author_association: 'MEMBER',
            html_url: 'https://github.com/o/r/issues/201',
            body: createdBody,
            labels: repaired ? [{ name: 'review:queued' }] : [],
          },
        }),
        addLabels: async ({ issue_number, labels }) => {
          addLabelsCalls++;
          assert.equal(issue_number, 201);
          assert.deepEqual(labels, ['review:queued']);
          repaired = true;
          return { data: [{ name: 'review:queued' }] };
        },
        createComment: async () => ({ data: { id: 1 } }),
      },
    },
  };

  const result = await fileReviewIssues({
    github,
    core,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      { source_path: 'examples/repaired.ipynb', review_id: UUID_1, disposition: 'create_new', pr_author: 'alice' },
    ],
  });

  assert.equal(addLabelsCalls, 1);
  assert.equal(result.failed.length, 0);
  assert.equal(result.confirmed.length, 1);
  assert.equal(result.confirmed[0].action, 'created_repaired_label');
  assert.equal(result.labelRepairs.length, 1);
  assert.ok(core.logs.warning.some((w) => /on-issue-opened\.yml does not replay/i.test(w)));
});

test('fileReviewIssues: addLabels timeout/403 does not retry, withholds UUID injection, and records issue number', async () => {
  const core = makeCore();
  let addLabelsCalls = 0;
  let commentCalled = false;
  let createdBody = '';
  const github = {
    rest: {
      issues: {
        create: async (params) => {
          createdBody = params.body;
          return {
            data: {
              number: 202,
              state: 'open',
              author_association: 'MEMBER',
              html_url: 'https://github.com/o/r/issues/202',
              body: params.body,
              labels: [],
            },
          };
        },
        get: async () => ({
          data: {
            number: 202,
            state: 'open',
            author_association: 'MEMBER',
            html_url: 'https://github.com/o/r/issues/202',
            body: createdBody,
            labels: [],
          },
        }),
        addLabels: async () => {
          addLabelsCalls++;
          throw new Error('Request timed out');
        },
        createComment: async () => {
          commentCalled = true;
        },
      },
    },
  };

  const result = await fileReviewIssues({
    github,
    core,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      { source_path: 'examples/dropped.ipynb', review_id: UUID_1, disposition: 'create_new', pr_author: 'alice' },
    ],
  });

  assert.equal(addLabelsCalls, 1);
  assert.equal(result.confirmed.length, 0);
  assert.equal(result.failed.length, 1);
  assert.equal(result.failed[0].issue_number, 202);
  assert.equal(commentCalled, false);
});

test('fileReviewIssues: retries previously unlabeled issue via reuse + needs_label_repair without creating duplicate', async () => {
  const core = makeCore();
  let createCalled = false;
  let addLabelsCalled = 0;
  let repaired = false;
  const github = {
    rest: {
      issues: {
        create: async () => {
          createCalled = true;
        },
        get: async () => ({
          data: makeIssue(202, {
            state: 'open',
            labels: repaired ? ['review:queued'] : [],
            author_association: 'MEMBER',
            review_id: UUID_1,
            source_path: 'examples/dropped.ipynb',
          }),
        }),
        addLabels: async ({ issue_number, labels }) => {
          addLabelsCalled++;
          assert.equal(issue_number, 202);
          assert.deepEqual(labels, ['review:queued']);
          repaired = true;
          return { data: [{ name: 'review:queued' }] };
        },
      },
    },
  };

  const result = await fileReviewIssues({
    github,
    core,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      {
        source_path: 'examples/dropped.ipynb',
        review_id: UUID_1,
        disposition: 'reuse',
        issue_number: 202,
        issue_labels: [],
        needs_label_repair: true,
      },
    ],
  });

  assert.equal(createCalled, false);
  assert.equal(addLabelsCalled, 1);
  assert.equal(result.failed.length, 0);
  assert.equal(result.confirmed.length, 1);
  assert.equal(result.confirmed[0].action, 'reused_repaired_label');
  assert.equal(result.confirmed[0].review_id, UUID_1);
});

test('fileReviewIssues: reuse with tutorial-review:queued live-verifies and confirms without modifying labels', async () => {
  const core = makeCore();
  let mutated = false;
  let getCalls = 0;
  const github = {
    rest: {
      issues: {
        get: async () => {
          getCalls++;
          return {
            data: makeIssue(57, {
              state: 'open',
              labels: ['tutorial-review:queued'],
              author_association: 'MEMBER',
              review_id: UUID_1,
              source_path: 'tutorials/about_neurodesk/MySt_neurodesk.ipynb',
            }),
          };
        },
        create: async () => {
          mutated = true;
        },
        addLabels: async () => {
          mutated = true;
        },
      },
    },
  };

  const result = await fileReviewIssues({
    github,
    core,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      {
        source_path: 'tutorials/about_neurodesk/MySt_neurodesk.ipynb',
        review_id: UUID_1,
        disposition: 'reuse',
        issue_number: 57,
        issue_labels: ['tutorial-review:queued'],
        needs_label_repair: false,
      },
    ],
  });

  assert.equal(getCalls, 1);
  assert.equal(mutated, false);
  assert.equal(result.failed.length, 0);
  assert.equal(result.confirmed.length, 1);
  assert.equal(result.confirmed[0].action, 'reused');
});

test('fileReviewIssues: create_new for tutorials/ uses and repairs tutorial-review:queued', async () => {
  const core = makeCore();
  const createdLabels = [];
  const repairedLabels = [];
  let repaired = false;
  const github = {
    rest: {
      issues: {
        create: async ({ labels, body }) => {
          createdLabels.push(labels);
          return {
            data: {
              number: 250,
              state: 'open',
              html_url: 'https://github.com/o/r/issues/250',
              author_association: 'MEMBER',
              labels: [],
              body,
            },
          };
        },
        get: async () => ({
          data: makeIssue(250, {
            state: 'open',
            labels: repaired ? ['tutorial-review:queued'] : [],
            author_association: 'MEMBER',
            review_id: UUID_1,
            source_path: 'tutorials/about_neurodesk/new_tutorial.ipynb',
          }),
        }),
        addLabels: async ({ labels }) => {
          repairedLabels.push(labels);
          repaired = true;
          return { data: labels.map((name) => ({ name })) };
        },
        createComment: async () => ({ data: { id: 1 } }),
      },
    },
  };

  const result = await fileReviewIssues({
    github,
    core,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      {
        source_path: 'tutorials/about_neurodesk/new_tutorial.ipynb',
        review_id: UUID_1,
        disposition: 'create_new',
      },
    ],
  });

  assert.deepEqual(createdLabels, [['tutorial-review:queued']]);
  assert.deepEqual(repairedLabels, [['tutorial-review:queued']]);
  assert.equal(result.failed.length, 0);
  assert.equal(result.confirmed.length, 1);
  assert.equal(result.confirmed[0].action, 'created_repaired_label');
});

test('reconcileCandidates: defers recent open tutorial-review:queued issue without block (trusted and untrusted) and tie-breaks queued aliases by highest issue number', () => {
  const recentTrusted = makeIssue(80, {
    state: 'open',
    labels: ['tutorial-review:queued'],
    created_at: RECENT_ISO,
    includeBlock: false,
    form_path: 'tutorials/about_neurodesk/pending.ipynb',
  });
  const recentUntrusted = makeIssue(81, {
    state: 'open',
    labels: ['tutorial-review:queued'],
    author_association: 'NONE',
    created_at: RECENT_ISO,
    includeBlock: false,
    form_path: 'tutorials/about_neurodesk/pending_ext.ipynb',
  });
  const queuedLow = makeIssue(50, {
    state: 'open',
    labels: ['review:queued'],
    review_id: UUID_2,
    source_path: 'tutorials/about_neurodesk/dup.ipynb',
  });
  const tutorialHigh = makeIssue(60, {
    state: 'open',
    labels: ['tutorial-review:queued'],
    review_id: UUID_2,
    source_path: 'tutorials/about_neurodesk/dup.ipynb',
  });
  const { reconciled, quarantined, deferred } = reconcileCandidates({
    candidates: [
      { source_path: 'tutorials/about_neurodesk/pending.ipynb', review_id: UUID_1 },
      { source_path: 'tutorials/about_neurodesk/pending_ext.ipynb', review_id: UUID_3 },
      { source_path: 'tutorials/about_neurodesk/dup.ipynb', review_id: UUID_4 },
    ],
    issues: [recentTrusted, recentUntrusted, queuedLow, tutorialHigh],
    owners: {},
    nowMs: NOW_MS,
  });
  assert.equal(reconciled[0].disposition, 'defer_pending_metadata');
  assert.deepEqual(reconciled[0].issue_numbers, [80]);
  assert.equal(reconciled[1].disposition, 'defer_pending_metadata');
  assert.deepEqual(reconciled[1].issue_numbers, [81]);
  assert.equal(reconciled[2].disposition, 'reuse');
  assert.equal(reconciled[2].issue_number, 60);
  assert.equal(quarantined.length, 0);
  assert.equal(deferred.length, 2);
});

test('fileReviewIssues: reuse + needs_label_repair for tutorials/ repairs with tutorial-review:queued', async () => {
  const core = makeCore();
  const repairedLabels = [];
  let repaired = false;
  const github = {
    rest: {
      issues: {
        get: async () => ({
          data: makeIssue(251, {
            state: 'open',
            labels: repaired ? ['tutorial-review:queued'] : [],
            author_association: 'MEMBER',
            review_id: UUID_1,
            source_path: 'tutorials/phase_processing/unlabeled.ipynb',
          }),
        }),
        addLabels: async ({ labels }) => {
          repairedLabels.push(labels);
          repaired = true;
          return { data: labels.map((name) => ({ name })) };
        },
      },
    },
  };

  const result = await fileReviewIssues({
    github,
    core,
    owner: 'o',
    repo: 'r',
    delayMs: 0,
    readRetryDelayMs: 0,
    candidates: [
      {
        source_path: 'tutorials/phase_processing/unlabeled.ipynb',
        review_id: UUID_1,
        disposition: 'reuse',
        issue_number: 251,
        issue_labels: [],
        needs_label_repair: true,
      },
    ],
  });

  assert.deepEqual(repairedLabels, [['tutorial-review:queued']]);
  assert.equal(result.failed.length, 0);
  assert.equal(result.confirmed.length, 1);
  assert.equal(result.confirmed[0].action, 'reused_repaired_label');
});

// ---------------------------------------------------------------------------
// checkOpenInjectPr tests (paginated, same-repo, fail-closed)
// ---------------------------------------------------------------------------

test('checkOpenInjectPr: paginates, ignores fork & deleted-fork PRs, detects page-2 same-repo auto-inject PR', async () => {
  const github = {
    rest: {
      pulls: {
        list: async ({ page }) => {
          if (page === 1) {
            return {
              status: 200,
              headers: { link: '<https://api.github.com/repos/neurodesk/neurodeskedu/pulls?page=2>; rel="next"' },
              data: [
                {
                  number: 10,
                  html_url: 'https://github.com/neurodesk/neurodeskedu/pull/10',
                  base: { ref: 'main' },
                  head: { ref: 'review/auto-inject-fork', repo: { full_name: 'attacker/neurodeskedu' } },
                },
                {
                  number: 11,
                  html_url: 'https://github.com/neurodesk/neurodeskedu/pull/11',
                  base: { ref: 'main' },
                  head: {
                    ref: 'review/auto-inject-deleted-fork',
                    repo: null,
                    label: 'attacker:review/auto-inject-deleted-fork',
                    user: { login: 'attacker' },
                  },
                },
              ],
            };
          }
          return {
            status: 200,
            headers: {},
            data: [
              {
                number: 260,
                html_url: 'https://github.com/neurodesk/neurodeskedu/pull/260',
                base: { ref: 'main' },
                head: { ref: 'review/auto-inject-20261222-010203', repo: { full_name: 'neurodesk/neurodeskedu' } },
              },
            ],
          };
        },
      },
    },
  };

  const res = await checkOpenInjectPr({
    github,
    owner: 'neurodesk',
    repo: 'neurodeskedu',
    retryDelayMs: 0,
  });
  assert.equal(res.skip, true);
  assert.deepEqual(res.existingPrs, [
    {
      number: 260,
      url: 'https://github.com/neurodesk/neurodeskedu/pull/260',
      head_ref: 'review/auto-inject-20261222-010203',
    },
  ]);
});

test('checkOpenInjectPr: fails closed on malformed PR payload, missing head.repo, or contradictory owner signals', async () => {
  const badPayloads = [
    [{ number: 1, base: {}, head: { ref: 'review/auto-inject-1' } }],
    [{ number: 2, base: { ref: 'main' }, head: { ref: 'review/auto-inject-2', repo: null } }],
    [
      {
        number: 3,
        base: { ref: 'main' },
        head: {
          ref: 'review/auto-inject-3',
          repo: null,
          label: 'neurodesk:review/auto-inject-3',
          user: { login: 'attacker' },
        },
      },
    ],
    [
      {
        number: 4,
        base: { ref: 'main' },
        head: {
          ref: 'review/auto-inject-4',
          repo: null,
          label: 'attacker:review/auto-inject-4',
        },
      },
    ],
  ];
  for (const data of badPayloads) {
    const github = {
      rest: {
        pulls: {
          list: async () => ({ status: 200, headers: {}, data }),
        },
      },
    };
    await assert.rejects(
      () => checkOpenInjectPr({ github, owner: 'neurodesk', repo: 'neurodeskedu', retryDelayMs: 0 }),
      /missing/i
    );
  }
});

test('checkOpenInjectPr: fails closed on API error', async () => {
  const github = {
    rest: {
      pulls: {
        list: async () => {
          const err = new Error('Bad credentials');
          err.status = 401;
          throw err;
        },
      },
    },
  };

  await assert.rejects(
    () => checkOpenInjectPr({ github, owner: 'neurodesk', repo: 'neurodeskedu', retryDelayMs: 0 }),
    /Bad credentials/
  );
});

// ---------------------------------------------------------------------------
// End-to-end step wrapper tests (temp files, missing owners fail-closed)
// ---------------------------------------------------------------------------

test('runReconcile fails closed when ownersFile is missing', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nd-review-missing-owners-'));
  try {
    const missingFile = path.join(tmpDir, 'missing.json');
    fs.writeFileSync(missingFile, JSON.stringify([]));
    await assert.rejects(
      () =>
        runReconcile({
          github: {},
          core: makeCore(),
          owner: 'neurodesk',
          repo: 'neurodeskedu-reviews',
          missingFile,
          ownersFile: path.join(tmpDir, 'does-not-exist.json'),
          outputFile: path.join(tmpDir, 'out.json'),
          quarantinedFile: path.join(tmpDir, 'q.json'),
          deferredFile: path.join(tmpDir, 'd.json'),
        }),
      /Missing UUID ownership manifest/
    );
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('runReconcile / runFileIssues / runCheckOpenInjectPr wire temp files and outputs cleanly', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'nd-review-issues-'));
  try {
    const missingFile = path.join(tmpDir, 'missing.json');
    const ownersFile = path.join(tmpDir, 'owners.json');
    const reconciledFile = path.join(tmpDir, 'reconciled.json');
    const quarantinedFile = path.join(tmpDir, 'quarantined.json');
    const deferredFile = path.join(tmpDir, 'deferred.json');
    const confirmedFile = path.join(tmpDir, 'confirmed.json');
    const failedFile = path.join(tmpDir, 'failed.json');

    fs.writeFileSync(missingFile, JSON.stringify([{ source_path: 'examples/a.ipynb', review_id: UUID_1 }]));
    fs.writeFileSync(ownersFile, JSON.stringify({}));

    const core = makeCore();
    const github = {
      rest: {
        issues: {
          listForRepo: async () => ({
            status: 200,
            headers: {},
            data: [
              makeIssue(50, {
                state: 'open',
                labels: ['review:queued'],
                review_id: UUID_2,
                source_path: 'examples/other.ipynb',
              }),
            ],
          }),
          create: async (params) => ({
            data: {
              number: 51,
              state: 'open',
              author_association: 'MEMBER',
              html_url: 'https://github.com/neurodesk/neurodeskedu-reviews/issues/51',
              body: params.body,
              labels: [{ name: 'review:queued' }],
            },
          }),
        },
        pulls: {
          list: async () => ({ status: 200, headers: {}, data: [] }),
        },
      },
    };

    await runReconcile({
      github,
      core,
      owner: 'neurodesk',
      repo: 'neurodeskedu-reviews',
      missingFile,
      ownersFile,
      outputFile: reconciledFile,
      quarantinedFile,
      deferredFile,
      nowMs: NOW_MS,
    });
    assert.equal(core.logs.outputs.quarantined_count, '0');
    assert.equal(core.logs.outputs.deferred_count, '0');

    await runFileIssues({
      github,
      core,
      owner: 'neurodesk',
      repo: 'neurodeskedu-reviews',
      enrichedFile: reconciledFile,
      confirmedFile,
      failedFile,
      dryRun: false,
      delayMs: 0,
    });
    assert.equal(core.logs.outputs.confirmed_count, '1');
    assert.equal(core.logs.outputs.failed_count, '0');

    await runCheckOpenInjectPr({
      github,
      core,
      owner: 'neurodesk',
      repo: 'neurodeskedu',
    });
    assert.equal(core.logs.outputs.skip, 'false');
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
