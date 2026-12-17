// REST wrappers for the /homebrew API (Mods, Games, Tools and Ports tabs). Same contract as
// catalogue.ts: one place for URLs, failures are THROWN so the tab can say so.
import { API_BASE } from '../composables/useNodes'

const BASE = `${API_BASE}/homebrew`
const enc = encodeURIComponent

export type HomebrewKind = 'mods' | 'games' | 'tools' | 'ports' | 'decomps'
export type HomebrewAction = 'build'   // scripts present in the folder

export interface HomebrewParam {
  key: string
  default: string
  value: string
  help: string            // the comment lines above the key in its .env
  scope: 'game' | 'item'  // game = shared by every mod of the game (mods/<game>/.env)
}

export interface HomebrewVersionDownloads {
  version: string         // "1.0", "1.0-beta"
  name: string
  url: string
  prerelease: boolean
  count: number           // the sum of the release's assets' download counts
}

export interface HomebrewDownloads {
  total: number
  versions: HomebrewVersionDownloads[]   // newest first
  checked: string         // when GitHub was asked, local time
}

export interface HomebrewRelease {
  url: string
  name: string
  version: string | null  // "1.0", "1.0-beta"
  stable: boolean         // false = only a pre-release exists
  downloads: HomebrewDownloads
  source: string          // "<owner>/<repo> <tag-prefix>", from the RELEASE file
  bundledWith: string[]   // other items released together (same source): the counts are shared
}

export interface HomebrewGame {
  system: string          // catalogue system, e.g. "megadrive"
  key: string             // catalogue game key, e.g. "sonic-the-hedgehog"
  title: string           // catalogue title (the key if the game isn't listed)
  listed: boolean         // present in the catalogue: cover + Media link work
}

export interface HomebrewOutput {
  path: string            // the file the last build announced (##OUTPUT:)
  at: string              // when, local time
}

export interface HomebrewTarget {
  id: string              // node id, "lab" first
  name: string
  kind: string            // catalogue send strategy (batocera | sd), or "script" for deploy.sh
}

// One decomp's levels (GET /homebrew/decomp?path=): what its tools/progress.py prints (fixed-width
// text, shown as it is), cached by the API until the folder's commit changes or a day passes
export interface HomebrewDecomp {
  name: string            // the folder, e.g. "crazy-taxi-decomp", "s1disasm"
  path: string            // repo-relative
  commit: string | null   // its git HEAD the levels were read at
  progress: string | null // progress.py's printout; null when it has none (a disassembly)
  updated: number | null  // epoch seconds of that run
  error: string | null    // why there is nothing (no such folder, progress.py failed)
}

export interface HomebrewItem {
  id: string              // "<node>/<kind>/<game>/<mod>" or "<node>/<kind>/<name>"
  node: string
  nodeName: string        // the console's full name, e.g. "Mega Drive"
  kind: HomebrewKind
  group: string | null    // the game, for mods
  name: string
  title: string           // README.md heading, else the folder name
  description: string | null
  path: string            // repo-relative folder
  actions: HomebrewAction[]
  params: HomebrewParam[]
  paramsPaths: string[]   // the .env files the params are saved to (game's, then its own)
  running: boolean
  runningSend: string | null        // the node a running job sends to (null = a build)
  release: HomebrewRelease | null   // from a RELEASE file: newest stable GitHub release
  noRelease: string | null          // MOD_NO_RELEASE: why this one can never be published
  public: boolean                   // PUBLIC in its own .env: the build that goes out, shown under its mod (same name, same console)
  game: HomebrewGame | null         // from the game's CATALOGUE file
  system: string                    // the system this item's build IS, so where it is filed and sent
  origin: string | null             // a port only: the system the game came FROM (its build is for `system`)
  originName: string | null         // that system's console name, or its catalogue key when it has no node
  output: HomebrewOutput | null     // last build output, if the file still exists
  sendTargets: HomebrewTarget[]     // nodes Send can take it to (catalogue send, or its deploy.sh)
  favourite: boolean                // starred: pinned on top of the list (catalogue/favourites.json)
  decomp: string | null             // config.json's decomp: the folder name of what it is built on (its sibling)
  hasProgress?: boolean             // a decomp item only: its folder has tools/progress.py
  flavour?: 'decomp' | 'disasm' | 'recomp' | 'port'   // a Disasm / Decomp / Recomp tab item: which it is (port: a decomp's native port)
  port?: boolean                    // a decomp's native port: Build copies it to Batocera, Play starts it there, Stop ends it
  recomp?: boolean                  // a recomp (a program for this computer): Build makes it, Play runs it, nothing is sent
}

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    let msg = `HTTP ${res.status}`
    try { msg = (await res.json()).error || msg } catch { /* not json */ }
    throw new Error(msg)
  }
  return res.json() as Promise<T>
}

export async function listItems(): Promise<HomebrewItem[]> {
  return (await json<{ items: HomebrewItem[] }>(await fetch(BASE))).items
}

// One decomp's levels by its repo-relative folder: an item's sibling, path = the item's folder's
// parent + its decomp name. refresh runs progress.py again instead of the cached printout.
export async function getDecomp(path: string, refresh = false): Promise<HomebrewDecomp> {
  return json<HomebrewDecomp>(await fetch(`${BASE}/decomp?path=${enc(path)}${refresh ? '&refresh=1' : ''}`))
}

// A decomp's progress badge, as an image URL (404 when the folder has none)
export const badgeUrl = (path: string) => `${BASE}/badge?path=${enc(path)}`

// Ask GitHub for the releases (and their download counts) again instead of the cached copy
export async function refreshReleases(): Promise<HomebrewItem[]> {
  return (await json<{ items: HomebrewItem[] }>(await fetch(`${BASE}/releases/refresh`, { method: 'POST' }))).items
}

export async function saveParams(id: string, values: Record<string, string>): Promise<HomebrewItem> {
  return json<HomebrewItem>(await fetch(`${BASE}/params?id=${enc(id)}`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ values }),
  }))
}

// Star or un-star an item, as the Media tab stars games (same favourites.json)
export async function setFavourite(id: string, on: boolean): Promise<void> {
  await json<{ ok: boolean }>(await fetch(`${BASE}/favourite?id=${enc(id)}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ on }),
  }))
}

// The run's terminal tab was closed: the API drops the finished job's kept console
export async function forgetRun(id: string): Promise<void> {
  await json<{ forgotten: boolean }>(await fetch(`${BASE}/forget?id=${enc(id)}`, { method: 'POST' }))
}

export async function stopItem(id: string): Promise<boolean> {
  return (await json<{ stopped: boolean }>(await fetch(`${BASE}/stop?id=${enc(id)}`, { method: 'POST' }))).stopped
}

// Start: the last build, straight from its dev tree (no rebuild, nothing copied), in the
// system's desktop emulator. The API says why when it can't (nothing built, no emulator).
export async function startItem(id: string): Promise<void> {
  await json<{ ok: boolean }>(await fetch(`${BASE}/start?id=${enc(id)}`, { method: 'POST' }))
}

// output: the last build's folder instead of the item's source folder
export async function openFolder(id: string, output = false): Promise<void> {
  await json<{ opened: string }>(await fetch(`${BASE}/open?id=${enc(id)}${output ? '&output=1' : ''}`, { method: 'POST' }))
}

// Build (no node): build, publish to Lab, sync. Send (node): the same, then send it there.
// attach: only follow the item's running job (replayed from its start); never starts one.
export function streamUrl(id: string, node?: string, attach = false): string {
  return `${BASE}/stream?id=${enc(id)}${node ? `&node=${enc(node)}` : ''}${attach ? '&attach=1' : ''}`
}
