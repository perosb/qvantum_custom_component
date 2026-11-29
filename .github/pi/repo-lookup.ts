/**
 * Repo Lookup Extension (pi-review)
 *
 * Five read-only tools for the PR reviewer, scoped to the checked-out pull
 * request: `repo_grep`, `repo_read`, `repo_ls`, `repo_tags` and `repo_at_ref`.
 *
 * The reviewer runs without pi's built-in tools so that a prompt-injected diff
 * cannot read credentials or run commands. That safety has a cost: the model
 * only sees the diff, so it cannot tell whether a symbol, file or call site
 * already exists — and "not in the diff" is not "not in the repository". These
 * tools cover that lookup while staying inside the working tree: no network, no
 * shell, no paths outside the checkout.
 *
 * `repo_tags` and `repo_at_ref` are the one place a child process is used, and
 * it is `git` alone, always with an argument array (never a shell): the
 * repository's rules cannot be checked from the working tree — whether a
 * `SUMMARY_SCHEMA_VERSION` was already shipped by a tag, and what a changed
 * line looked like before the diff, are both history questions. Measured
 * 2026-11-29: a review of #596 had to *guess* the schema-version answer because
 * no such tool existed, while the tags were already fetched into the checkout.
 *
 * Set PI_REVIEW_ROOT to pin the root; it defaults to the working directory
 * (the checkout in CI). PI_REVIEW_BASE / PI_REVIEW_HEAD supply the `base` and
 * `head` aliases.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import { execFileSync } from "node:child_process";
import { readdirSync, readFileSync, statSync } from "node:fs";
import type { Dirent } from "node:fs";
import { join, relative, resolve, sep } from "node:path";

const REPO_ROOT = resolve(process.env.PI_REVIEW_ROOT || process.cwd());

/** Directories that never hold reviewable source. */
const SKIP_DIRS = new Set([
  ".git",
  ".venv",
  ".mypy_cache",
  ".pytest_cache",
  ".ruff_cache",
  "__pycache__",
  "build",
  "dist",
  "htmlcov",
  "node_modules",
]);

const MAX_FILES = 8000;
const MAX_FILE_BYTES = 2_000_000;
const MAX_RESULTS = 60;
const MAX_READ_LINES = 400;
const MAX_LIST_ENTRIES = 400;
const MAX_TAGS = 60;
const MAX_OUTPUT_CHARS = 14_000;
const GIT_TIMEOUT_MS = 5000;

/**
 * A revision name git may be asked about: no leading dash (which would read as
 * an option) and no `..` (which would silently mean a range).
 */
const REF_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$/;

/** Resolve a repo-relative path, rejecting anything outside the checkout. */
function scopedPath(input: string | undefined): string | undefined {
  if (!input || input.trim() === "" || input === ".") return REPO_ROOT;
  const absolute = resolve(REPO_ROOT, input);
  if (absolute !== REPO_ROOT && !absolute.startsWith(REPO_ROOT + sep)) {
    return undefined;
  }
  return absolute;
}

/** A path inside a git object spec must be repo-relative and stay inside. */
function cleanRepoPath(input: string): string {
  const trimmed = input.trim().replace(/^\.\//, "");
  const segments = trimmed.split(/[\\/]/);
  if (trimmed === "" || trimmed.startsWith("/") || segments.includes("..")) {
    throw new Error(`path must be repo-relative: ${input}`);
  }
  return trimmed;
}

function collectFiles(target: string, out: string[]): void {
  let stats;
  try {
    stats = statSync(target);
  } catch {
    return;
  }
  if (stats.isFile()) {
    out.push(target);
    return;
  }
  if (!stats.isDirectory()) return;

  let entries;
  try {
    entries = readdirSync(target, { withFileTypes: true });
  } catch {
    return;
  }
  for (const entry of entries) {
    if (out.length >= MAX_FILES) return;
    if (entry.isSymbolicLink()) continue;
    if (entry.isDirectory()) {
      if (SKIP_DIRS.has(entry.name)) continue;
      collectFiles(join(target, entry.name), out);
    } else if (entry.isFile()) {
      out.push(join(target, entry.name));
    }
  }
}

/** Read a text file, or undefined for binary/oversized/unreadable files. */
function readTextFile(path: string): string | undefined {
  try {
    if (statSync(path).size > MAX_FILE_BYTES) return undefined;
    const text = readFileSync(path, "utf8");
    return text.includes("\u0000") ? undefined : text;
  } catch {
    return undefined;
  }
}

function rel(path: string): string {
  return relative(REPO_ROOT, path).split(sep).join("/");
}

function capOutput(body: string, hint: string): string {
  if (body.length <= MAX_OUTPUT_CHARS) return body;
  return `${body.slice(0, MAX_OUTPUT_CHARS)}\n… ${hint}`;
}

/**
 * Render a numbered window of `lines`, optionally keeping only matches.
 * `start_line` is 1-based, as in the file.
 */
function renderWindow(
  header: string,
  lines: string[],
  startLine: number,
  limit: number,
  pattern?: RegExp,
): string {
  const selected: string[] = [];
  let lastIndex = startLine - 2;
  for (let index = startLine - 1; index < lines.length; index += 1) {
    if (pattern && !pattern.test(lines[index])) continue;
    selected.push(`${index + 1}: ${lines[index]}`);
    lastIndex = index;
    if (selected.length >= limit) break;
  }

  if (selected.length === 0) {
    const what = pattern ? `no line matching /${pattern.source}/` : "nothing";
    return `${header}\n(${what} from line ${startLine})`;
  }

  let body = [header, ...selected].join("\n");
  if (lastIndex + 1 < lines.length && selected.length >= limit) {
    body +=
      `\n… stopped at ${limit} line(s), last shown ${lastIndex + 1} of ` +
      `${lines.length}; continue with start_line=${lastIndex + 2}.`;
  }
  return body;
}

/**
 * Run one git command against the checkout, without a shell.
 *
 * Arguments are always an array, the ref and path are validated by the caller,
 * and the pager is disabled so nothing can wait on a terminal.
 */
function git(args: string[]): string {
  try {
    return execFileSync("git", ["-C", REPO_ROOT, "--no-pager", ...args], {
      encoding: "utf8",
      timeout: GIT_TIMEOUT_MS,
      maxBuffer: 16 * 1024 * 1024,
      stdio: ["ignore", "pipe", "pipe"],
      env: { ...process.env, GIT_TERMINAL_PROMPT: "0" },
    });
  } catch (error) {
    const failure = error as { stderr?: string | Buffer; message?: string };
    const detail = String(failure.stderr ?? "").trim().split("\n")[0];
    throw new Error(
      `git ${args[0]} failed: ${detail || failure.message || "unknown error"}`,
    );
  }
}

/** Map `base`/`head` to the commits under review; validate anything else. */
function resolveRef(input: string): string {
  const raw = input.trim();
  const alias = raw.toLowerCase();
  if (alias === "base" || alias === "head") {
    const sha = (alias === "base" ? process.env.PI_REVIEW_BASE : process.env.PI_REVIEW_HEAD)?.trim();
    // A set-but-unusable value must not silently resolve to a different commit
    // than the one the diff was built from.
    if (sha) {
      if (!REF_PATTERN.test(sha) || sha.includes("..")) {
        throw new Error(`invalid ${alias} revision from the environment: ${sha}`);
      }
      return sha;
    }
    return alias === "base" ? "origin/main" : "HEAD";
  }
  if (!REF_PATTERN.test(raw) || raw.includes("..")) {
    throw new Error(`invalid revision: ${input}`);
  }
  return raw;
}

export default function repoLookupExtension(pi: ExtensionAPI) {
  pi.registerTool({
    name: "repo_grep",
    label: "Repo grep",
    description:
      "Search the checked-out repository for a regular expression, one match per line, with repo-relative paths and line numbers. Read-only and confined to the checkout. Use it to check whether a symbol, file, call site, translation key or entity already exists before reporting it as missing.",
    promptSnippet:
      "Search the checked-out repository (regex, repo-scoped) to verify that code exists before flagging it as missing",
    promptGuidelines: [
      "Call repo_grep (or repo_read) before reporting that a function, file, call site, translation key, entity or wiring is missing: absence in the diff is not absence in the repository.",
    ],
    parameters: Type.Object({
      pattern: Type.String({
        description:
          "JavaScript regular expression matched against each line, e.g. \"def resolve_indoor_metric_key\".",
      }),
      path: Type.Optional(
        Type.String({
          description:
            "Repo-relative file or directory to search (default: the whole checkout).",
        }),
      ),
      max_results: Type.Optional(
        Type.Number({
          description: `Maximum matching lines to return (default ${MAX_RESULTS}).`,
        }),
      ),
    }),
    annotations: { readOnlyHint: true, openWorldHint: false },
    async execute(_toolCallId, params) {
      const target = scopedPath(params.path);
      if (target === undefined) {
        throw new Error("path escapes the repository checkout");
      }
      let pattern: RegExp;
      try {
        pattern = new RegExp(params.pattern);
      } catch (error) {
        throw new Error(`invalid regular expression: ${String(error)}`);
      }
      const limit = Math.min(
        Math.max(1, Math.trunc(params.max_results ?? MAX_RESULTS)),
        500,
      );

      const files: string[] = [];
      collectFiles(target, files);

      const matches: string[] = [];
      let scanned = 0;
      for (const file of files) {
        if (matches.length >= limit) break;
        const text = readTextFile(file);
        if (text === undefined) continue;
        scanned += 1;
        const lines = text.split("\n");
        for (let index = 0; index < lines.length; index += 1) {
          if (!pattern.test(lines[index])) continue;
          matches.push(`${rel(file)}:${index + 1}: ${lines[index].trimEnd()}`);
          if (matches.length >= limit) break;
        }
      }

      const header =
        matches.length === 0
          ? `No match for /${params.pattern}/ under ${rel(target) || "."} (${scanned} files scanned).`
          : `${matches.length} match(es) for /${params.pattern}/ under ${rel(target) || "."}:`;
      let body = [header, ...matches].join("\n");
      if (body.length > MAX_OUTPUT_CHARS) {
        body = `${body.slice(0, MAX_OUTPUT_CHARS)}\n… truncated; narrow the pattern or path.`;
      }
      return { content: [{ type: "text", text: body }], details: undefined };
    },
  });

  pi.registerTool({
    name: "repo_read",
    label: "Repo read",
    description:
      "Read a file from the checked-out repository with line numbers. Read-only and confined to the checkout. Use it to confirm how existing code, a resolver or a call site actually works before flagging the diff; pass `pattern` to keep only matching lines of a long file.",
    promptSnippet:
      "Read a file from the checked-out repository (read-only, repo-scoped), optionally only the lines matching a pattern",
    promptGuidelines: [
      "Call repo_read when a review claim depends on how existing, unchanged code behaves.",
      "Use repo_read with a `pattern` instead of reading a long data fixture in windows.",
    ],
    parameters: Type.Object({
      path: Type.String({
        description: "Repo-relative file path, e.g. custom_components/qvantum/statistics.py.",
      }),
      pattern: Type.Optional(
        Type.String({
          description:
            "Keep only lines matching this JavaScript regular expression, with their line numbers, e.g. \"^\\s+dry_run|blocker\".",
        }),
      ),
      start_line: Type.Optional(
        Type.Number({ description: "First line to return (1-based, default 1)." }),
      ),
      limit: Type.Optional(
        Type.Number({
          description: `Maximum lines to return (default ${MAX_READ_LINES}).`,
        }),
      ),
    }),
    annotations: { readOnlyHint: true, openWorldHint: false },
    async execute(_toolCallId, params) {
      const target = scopedPath(params.path);
      if (target === undefined) {
        throw new Error("path escapes the repository checkout");
      }
      const text = readTextFile(target);
      if (text === undefined) {
        throw new Error(`not a readable text file: ${params.path}`);
      }
      let pattern: RegExp | undefined;
      if (params.pattern) {
        try {
          pattern = new RegExp(params.pattern);
        } catch (error) {
          throw new Error(`invalid regular expression: ${String(error)}`);
        }
      }
      const start = Math.max(1, Math.trunc(params.start_line ?? 1));
      const limit = Math.min(
        Math.max(1, Math.trunc(params.limit ?? MAX_READ_LINES)),
        1000,
      );
      const lines = text.split("\n");
      const header = `${rel(target)} (${lines.length} lines)`;
      return {
        content: [
          {
            type: "text",
            text: capOutput(
              renderWindow(header, lines, start, limit, pattern),
              "truncated; use start_line/limit.",
            ),
          },
        ],
        details: undefined,
      };
    },
  });

  pi.registerTool({
    name: "repo_ls",
    label: "Repo list",
    description:
      "List a directory of the checked-out repository (names only, directories with a trailing slash), sorted, depth-limited. Read-only and confined to the checkout. Use it to learn which files exist in a folder — a grep cannot answer that when the names do not contain the word you would guess.",
    promptSnippet: "List a directory of the checkout (read-only, depth-limited)",
    promptGuidelines: [
      "Call repo_ls when the question is which files exist (a docs folder, a translations folder, a package) rather than where a term appears.",
    ],
    parameters: Type.Object({
      path: Type.Optional(
        Type.String({
          description: "Repo-relative directory (default: the repository root).",
        }),
      ),
      depth: Type.Optional(
        Type.Number({ description: "Recursion depth, 1-4 (default 2)." }),
      ),
    }),
    annotations: { readOnlyHint: true, openWorldHint: false },
    async execute(_toolCallId, params) {
      const target = scopedPath(params.path);
      if (target === undefined) {
        throw new Error("path escapes the repository checkout");
      }
      let stats;
      try {
        stats = statSync(target);
      } catch {
        throw new Error(`not a directory: ${params.path}`);
      }
      if (!stats.isDirectory()) {
        throw new Error(`not a directory: ${params.path}`);
      }
      const depth = Math.min(Math.max(1, Math.trunc(params.depth ?? 2)), 4);

      const entries: string[] = [];
      const walk = (dir: string, level: number, prefix: string): void => {
        let children: Dirent[];
        try {
          children = readdirSync(dir, { withFileTypes: true });
        } catch {
          return;
        }
        children.sort((left, right) => left.name.localeCompare(right.name));
        for (const child of children) {
          if (entries.length >= MAX_LIST_ENTRIES) return;
          if (child.isSymbolicLink()) continue;
          if (child.isDirectory()) {
            if (SKIP_DIRS.has(child.name)) continue;
            entries.push(`${prefix}${child.name}/`);
            if (level < depth) {
              walk(join(dir, child.name), level + 1, `${prefix}${child.name}/`);
            }
          } else if (child.isFile()) {
            entries.push(`${prefix}${child.name}`);
          }
        }
      };
      walk(target, 1, "");

      const header = `${rel(target) || "."}/ (depth ${depth}, ${entries.length} entr${
        entries.length === 1 ? "y" : "ies"
      })`;
      let body = [header, ...entries].join("\n");
      if (entries.length === 0) body = `${header}\n(empty)`;
      else if (entries.length >= MAX_LIST_ENTRIES) {
        body += `\n… truncated at ${MAX_LIST_ENTRIES} entries; narrow the path or lower depth.`;
      }
      return { content: [{ type: "text", text: body }], details: undefined };
    },
  });

  pi.registerTool({
    name: "repo_tags",
    label: "Repo tags",
    description:
      "List the repository's tags, newest first, with their creation dates. Read-only. Use it to establish which releases exist before reasoning about what users already run — e.g. whether a value a pull request changes was ever shipped.",
    promptSnippet: "List release tags newest first (read-only) to date a shipped value",
    promptGuidelines: [
      "Call repo_tags before concluding that a version, schema or constant was never released.",
    ],
    parameters: Type.Object({
      limit: Type.Optional(
        Type.Number({ description: `Tags to return (default 20, max ${MAX_TAGS}).` }),
      ),
    }),
    annotations: { readOnlyHint: true, openWorldHint: false },
    async execute(_toolCallId, params) {
      const limit = Math.min(
        Math.max(1, Math.trunc(params.limit ?? 20)),
        MAX_TAGS,
      );
      const output = git([
        "for-each-ref",
        "refs/tags",
        "--sort=-creatordate",
        `--count=${limit}`,
        "--format=%(creatordate:short)\t%(refname:short)",
      ]).trim();
      const rows = output === "" ? [] : output.split("\n");
      const header =
        rows.length === 0
          ? "No tags in this checkout (a shallow clone fetches none)."
          : `${rows.length} tag(s), newest first (date\tname):`;
      return {
        content: [{ type: "text", text: capOutput([header, ...rows].join("\n"), "truncated; lower limit.") }],
        details: undefined,
      };
    },
  });

  pi.registerTool({
    name: "repo_at_ref",
    label: "Repo read at revision",
    description:
      "Read a file as it existed at another revision: `ref` is a tag, branch or commit, or the alias `base`/`head` (the commits under review). Optional `pattern` keeps only matching lines. Read-only and confined to the checkout. Use it for history questions the working tree cannot answer — which value a tag already shipped, or what a changed line looked like before the diff.",
    promptSnippet:
      "Read a file at another revision (tag/branch/commit, or `base`) to answer a history question",
    promptGuidelines: [
      "Call repo_at_ref (not repo_read) when the answer depends on a revision other than the checkout: a tag, `base`, or a branch.",
      "A version bump is earned when an older tag already shipped the old value and is wrong when no release carried it — check with repo_tags + repo_at_ref instead of assuming.",
    ],
    parameters: Type.Object({
      ref: Type.String({
        description: "Tag, branch, commit SHA, or `base`/`head` for the commits under review.",
      }),
      path: Type.String({
        description: "Repo-relative file path, e.g. custom_components/qvantum/summary.py.",
      }),
      pattern: Type.Optional(
        Type.String({ description: "Keep only lines matching this JavaScript regular expression." }),
      ),
      start_line: Type.Optional(
        Type.Number({ description: "First line to return (1-based, default 1)." }),
      ),
      limit: Type.Optional(
        Type.Number({ description: `Maximum lines to return (default ${MAX_READ_LINES}).` }),
      ),
    }),
    annotations: { readOnlyHint: true, openWorldHint: false },
    async execute(_toolCallId, params) {
      const ref = resolveRef(params.ref);
      const path = cleanRepoPath(params.path);
      let pattern: RegExp | undefined;
      if (params.pattern) {
        try {
          pattern = new RegExp(params.pattern);
        } catch (error) {
          throw new Error(`invalid regular expression: ${String(error)}`);
        }
      }
      const start = Math.max(1, Math.trunc(params.start_line ?? 1));
      const limit = Math.min(
        Math.max(1, Math.trunc(params.limit ?? MAX_READ_LINES)),
        1000,
      );
      const text = git(["show", `${ref}:${path}`]);
      const lines = text.split("\n");
      // `git show` ends a text blob with a newline, which split turns into a
      // trailing empty element; dropping it keeps the line count honest.
      if (lines.length > 0 && lines[lines.length - 1] === "") lines.pop();
      const header = `${path} at ${params.ref} (${ref}) — ${lines.length} lines`;
      return {
        content: [
          {
            type: "text",
            text: capOutput(
              renderWindow(header, lines, start, limit, pattern),
              "truncated; use start_line/limit or narrow the pattern.",
            ),
          },
        ],
        details: undefined,
      };
    },
  });
}
