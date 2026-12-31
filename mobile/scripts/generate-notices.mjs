#!/usr/bin/env node
/**
 * Generates the third-party notices that ship with the app (web build and the Capacitor
 * iOS bundle, which is built from the same `build/` directory).
 *
 * Writes two files into `static/` (gitignored; Vite copies them into `build/`):
 *   - third-party-notices.json   read by /profile/about/licenses
 *   - THIRD_PARTY_NOTICES.txt     the same content as plain text
 *
 * What's included:
 *   - every package reachable from package.json "dependencies" (plus installed optional and
 *     peer dependencies), with the LICENSE/NOTICE/COPYING files each package ships;
 *   - dev-dependency packages whose code is compiled into the shipped bundle (the Svelte and
 *     SvelteKit client runtimes and their small runtime deps, Tailwind's preflight CSS);
 *   - supplements for things a package's own files don't cover: Apache Cordova code inside
 *     @capacitor/ios (Apache-2.0, whose NOTICE file isn't in the npm package), MPL-2.0
 *     source-code locations, and a license note for a package that declares none.
 *
 * Usage: node scripts/generate-notices.mjs [--out <dir>]
 */
import { existsSync, mkdirSync, readFileSync, readdirSync, realpathSync, writeFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = resolve(HERE, '..');

/** Dev dependencies that end up in the shipped JS/CSS. `deep: false` skips their own deps
 *  (build tooling such as the Svelte compiler's parser or Tailwind's PostCSS stack). */
export const BUNDLED_DEV_DEPENDENCIES = [
	{ name: 'svelte', deep: false },
	{ name: '@sveltejs/kit', deep: false },
	{ name: 'clsx', from: 'svelte', deep: false },
	{ name: 'esm-env', from: 'svelte', deep: false },
	{ name: 'devalue', from: '@sveltejs/kit', deep: false },
	{ name: 'tailwindcss', deep: false },
];

/**
 * @typedef {{file: string, text: string}} NoticeText
 * @typedef {{name: string, version: string, license: string, repository: string | null,
 *   homepage: string | null, texts: NoticeText[], notes: string[]}} NoticePackage
 * @typedef {{license?: string, copyright?: string, notes?: string[],
 *   extraTexts?: {file: string, path: string}[]}} Supplement
 */

/** Notes for licenses that require telling recipients where the source is (MPL-2.0 §3.2). */
const MPL_NOTE = (/** @type {NoticePackage} */ pkg) =>
	`This package is used unmodified under the Mozilla Public License 2.0 (MPL-2.0). ` +
	`Its source code is available from the npm registry (https://www.npmjs.com/package/${pkg.name}/v/${pkg.version})` +
	(pkg.repository ? ` and from ${pkg.repository}` : '') +
	`. A copy of the MPL-2.0 is at https://mozilla.org/MPL/2.0/.`;

/** Per-package supplements, keyed by package name. @type {Record<string, Supplement>} */
const SUPPLEMENTS = {
	'@capacitor/ios': {
		notes: [
			'The CapacitorCordova framework in this package contains code from Apache Cordova, ' +
				'licensed under the Apache License, Version 2.0 (full text below). Apache Cordova NOTICE:\n\n' +
				'Apache Cordova\nCopyright 2012 The Apache Software Foundation\n\n' +
				'This product includes software developed at\nThe Apache Software Foundation (http://www.apache.org/).',
		],
		extraTexts: [{ file: 'Apache-2.0 (Apache Cordova)', path: join(HERE, 'notices', 'Apache-2.0.txt') }],
	},
	'@mapbox/jsonlint-lines-primitives': {
		license: 'MIT',
		copyright: 'Copyright (C) 2012 Zachary Carter',
		notes: [
			'This package does not declare a license or ship a license file. It is a fork of ' +
				'jsonlint by Zach Carter (https://github.com/zaach/jsonlint), which is MIT-licensed.',
		],
	},
	'@supabase/supabase-js': { copyright: 'Copyright (c) 2020 Supabase' },
	'@supabase/auth-js': { copyright: 'Copyright (c) 2020 Supabase' },
	'@supabase/functions-js': { copyright: 'Copyright (c) 2020 Supabase' },
	'@supabase/postgrest-js': { copyright: 'Copyright (c) 2020 Supabase' },
	'@supabase/realtime-js': { copyright: 'Copyright (c) 2020 Supabase' },
	'@supabase/storage-js': { copyright: 'Copyright (c) 2020 Supabase' },
	katex: {
		notes: ['The KaTeX fonts bundled with this package are covered by the KaTeX license below.'],
	},
};

const MIT_TEXT = (/** @type {string} */ copyright) => `MIT License

${copyright}

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.`;

/** @param {any} author @returns {string | null} */
function authorName(author) {
	/** @type {string | undefined} */
	const raw = typeof author === 'string' ? author : author?.name;
	return raw ? raw.replace(/\s*[<(].*$/, '').trim() || null : null;
}

const LICENSE_FILE = /^(licen[cs]e|copying|notice|unlicense|ofl)(\.|-|$)/i;

/** @param {string} path @returns {any} */
function readJson(path) {
	return JSON.parse(readFileSync(path, 'utf8'));
}

/** @param {any} repo @returns {string | null} */
function repoUrl(repo) {
	const raw = typeof repo === 'string' ? repo : repo?.url;
	if (!raw) return null;
	let url = raw.replace(/^git\+/, '').replace(/\.git$/, '').replace(/^git:\/\//, 'https://');
	if (/^github:/.test(url)) url = `https://github.com/${url.slice(7)}`;
	else if (/^[\w.-]+\/[\w.-]+$/.test(url)) url = `https://github.com/${url}`;
	url = url.replace(/^ssh:\/\/git@github\.com/, 'https://github.com').replace(/^git@github\.com:/, 'https://github.com/');
	return /^https?:\/\//.test(url) ? url : null;
}

/** @param {any} pkg @returns {string} */
function licenseOf(pkg) {
	if (typeof pkg.license === 'string') return pkg.license;
	if (pkg.license?.type) return pkg.license.type;
	if (Array.isArray(pkg.licenses)) {
		const types = pkg.licenses.map((/** @type {any} */ l) => (typeof l === 'string' ? l : l?.type)).filter(Boolean);
		if (types.length) return types.length > 1 ? `(${types.join(' OR ')})` : types[0];
	}
	return 'UNKNOWN';
}

/** Find `name` the way Node does: walk up from `fromDir` through node_modules folders. */
/** @param {string} name @param {string} fromDir @returns {string | null} */
function resolvePackageDir(name, fromDir) {
	let dir = fromDir;
	for (;;) {
		const candidate = join(dir, 'node_modules', name, 'package.json');
		if (existsSync(candidate)) return realpathSync(dirname(candidate));
		const parent = dirname(dir);
		if (parent === dir) return null;
		dir = parent;
	}
}

/** @param {string} dir @returns {NoticeText[]} */
function licenseTexts(dir) {
	return readdirSync(dir, { withFileTypes: true })
		.filter((e) => e.isFile() && LICENSE_FILE.test(e.name))
		.map((e) => e.name)
		.sort()
		.map((file) => ({ file, text: readFileSync(join(dir, file), 'utf8').replace(/\r\n/g, '\n').trim() }))
		.filter((t) => t.text.length > 0);
}

/**
 * Walk the dependency graph from `rootDir`'s package.json.
 * @returns {NoticePackage[]}
 */
export function collectPackages(rootDir = MOBILE_ROOT, bundledDev = BUNDLED_DEV_DEPENDENCIES) {
	const root = readJson(join(rootDir, 'package.json'));
	/** key `name@version` -> record @type {Map<string, NoticePackage>} */
	const seen = new Map();
	const visitedDirs = new Set();

	/** @param {string} dir @param {boolean} deep */
	function visit(dir, deep) {
		if (visitedDirs.has(dir)) return;
		visitedDirs.add(dir);
		const pkg = readJson(join(dir, 'package.json'));
		if (!pkg.name || !pkg.version) return;
		const key = `${pkg.name}@${pkg.version}`;
		if (!seen.has(key)) {
			const supp = SUPPLEMENTS[pkg.name] ?? {};
			const record = {
				name: pkg.name,
				version: pkg.version,
				license: licenseOf(pkg) === 'UNKNOWN' && supp.license ? supp.license : licenseOf(pkg),
				repository: repoUrl(pkg.repository),
				homepage: typeof pkg.homepage === 'string' && /^https?:\/\//.test(pkg.homepage) ? pkg.homepage : null,
				texts: licenseTexts(dir),
				notes: [...(supp.notes ?? [])],
			};
			for (const extra of supp.extraTexts ?? []) {
				record.texts.push({ file: extra.file, text: readFileSync(extra.path, 'utf8').trim() });
			}
			if (record.texts.length === 0 && record.license === 'MIT') {
				const who = authorName(pkg.author);
				record.texts.push({
					file: 'MIT License (standard text; the package does not ship a license file)',
					text: MIT_TEXT(supp.copyright ?? `Copyright (c) ${who ?? `the ${pkg.name} authors`}`),
				});
			}
			if (/MPL/.test(record.license)) record.notes.push(MPL_NOTE(record));
			seen.set(key, record);
		}
		if (!deep) return;
		const names = new Set([
			...Object.keys(pkg.dependencies ?? {}),
			...Object.keys(pkg.optionalDependencies ?? {}),
			...Object.keys(pkg.peerDependencies ?? {}),
		]);
		for (const name of names) {
			// Type declarations never reach the bundle.
			if (name.startsWith('@types/') || name === 'undici-types') continue;
			const child = resolvePackageDir(name, dir);
			// Optional and peer deps may legitimately be absent.
			if (child) visit(child, true);
		}
	}

	for (const name of Object.keys(root.dependencies ?? {})) {
		const dir = resolvePackageDir(name, rootDir);
		if (!dir) throw new Error(`generate-notices: dependency "${name}" is not installed (run pnpm install)`);
		visit(dir, true);
	}
	for (const { name, from, deep } of bundledDev) {
		const base = from ? resolvePackageDir(from, rootDir) : rootDir;
		const dir = base && resolvePackageDir(name, base);
		if (!dir) throw new Error(`generate-notices: bundled package "${name}" is not installed`);
		visit(dir, deep);
	}

	return [...seen.values()].sort((a, b) => a.name.localeCompare(b.name) || a.version.localeCompare(b.version));
}

/** @param {NoticePackage[]} packages */
export function renderText(packages) {
	const rule = '='.repeat(78);
	const header = [
		'THIRD-PARTY SOFTWARE NOTICES',
		'',
		'Astraphe includes the open-source software listed below. Each component is',
		'provided under its own license, reproduced here. Generated at build time by',
		'mobile/scripts/generate-notices.mjs.',
		'',
	].join('\n');
	const body = packages.map((p) => {
		const lines = [rule, `${p.name} ${p.version}`, `License: ${p.license}`];
		if (p.repository) lines.push(`Source: ${p.repository}`);
		else if (p.homepage) lines.push(`Homepage: ${p.homepage}`);
		for (const n of p.notes) lines.push('', n);
		if (p.texts.length === 0) lines.push('', `(No license file is included in this package; license identifier: ${p.license}.)`);
		for (const t of p.texts) lines.push('', `--- ${t.file} ---`, '', t.text);
		return lines.join('\n');
	});
	return `${header}\n${body.join('\n\n')}\n`;
}

function main() {
	const args = process.argv.slice(2);
	const outIdx = args.indexOf('--out');
	const outDir = outIdx >= 0 ? resolve(args[outIdx + 1]) : join(MOBILE_ROOT, 'static');
	const packages = collectPackages();
	mkdirSync(outDir, { recursive: true });
	writeFileSync(join(outDir, 'third-party-notices.json'), JSON.stringify({ packages }) + '\n');
	writeFileSync(join(outDir, 'THIRD_PARTY_NOTICES.txt'), renderText(packages));
	const missing = packages.filter((p) => p.texts.length === 0).map((p) => `${p.name}@${p.version}`);
	console.log(`[generate-notices] ${packages.length} packages -> ${outDir}`);
	if (missing.length) console.log(`[generate-notices] no license file in: ${missing.join(', ')}`);
}

if (process.argv[1] && realpathSync(process.argv[1]) === fileURLToPath(import.meta.url)) main();
