<script setup lang="ts">
// The Homebrew tab: projects the /homebrew API discovers under nodes/local/<node>/homebrew,
// split into Mods / Ports / Games / Tools sub-tabs, plus Disasm / Decomp / Recomp: our own decomps and
// disassemblies next to a game's mods, mod or no mod, with how far along each is. Sub-tab and item ride the URL
// (/homebrew/mods/<node>/<game>/<mod>, /homebrew/games/<node>/<name>) so a reload keeps
// them. No polling: the list loads when the tab is first shown and on Refresh.
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useRuns } from '../../composables/useRuns'
import { useRunDurations } from '../../composables/useRunDurations'
import UiButton from '../ui/UiButton.vue'
import RomCard from '../RomCard.vue'
import HomebrewHead from './HomebrewHead.vue'
import HomebrewDecomp from './HomebrewDecomp.vue'
import { mainMetric, progressStyle, type Metric } from './decompMetric'
import UiFilterMenu from '../ui/UiFilterMenu.vue'
import UiSidePanel from '../ui/UiSidePanel.vue'
import UiPill from '../ui/UiPill.vue'
import UiStatusDot from '../ui/UiStatusDot.vue'
import UiSectionHead from '../ui/UiSectionHead.vue'
import UiSubTabs from '../ui/UiSubTabs.vue'
import { ICONS } from '../../composables/useIcons'
import { catalogueApi } from '../../api/catalogue'
import {
  listItems, saveParams, stopItem, openFolder, startItem, streamUrl, setFavourite, forgetRun, refreshReleases, getDecomp,
  type HomebrewItem, type HomebrewKind,
} from '../../api/homebrew'

const props = defineProps<{ active: boolean }>()
const route = useRoute()
const router = useRouter()

const KINDS: { kind: HomebrewKind; label: string }[] = [
  { kind: 'mods', label: 'Mods' },
  { kind: 'ports', label: 'Ports' },
  { kind: 'games', label: 'Games' },
  { kind: 'tools', label: 'Tools' },
  { kind: 'decomps', label: 'Disasm / Decomp / Recomp' },
]
const kind = computed<HomebrewKind>(() => {
  const k = route.name === 'homebrew' ? route.params.kind : undefined
  return k === 'games' || k === 'tools' || k === 'ports' || k === 'decomps' ? k : 'mods'
})
function setKind(k: HomebrewKind) { router.push({ name: 'homebrew', params: { kind: k } }) }

const all = ref<HomebrewItem[]>([])
const items = computed(() => all.value.filter(i => i.kind === kind.value))

// ── filters ──────────────────────────────────────────────────────────────────
// Search, then console and release state. Inside one filter a ticked value is enough (an item
// lives on ONE console, so "all of them" could only ever show nothing); across filters all
// of them must hold, as on the Media page. Kind is the tabs, so it is not a filter here.
type ReleaseState = 'released' | 'pre-release' | 'unreleased' | 'private'
const STATES: { key: ReleaseState; label: string }[] = [
  { key: 'released', label: 'Released' }, { key: 'pre-release', label: 'Pre-release' },
  { key: 'unreleased', label: 'Unreleased' }, { key: 'private', label: 'Private' },
]
const releaseState = (i: HomebrewItem): ReleaseState =>
  i.release ? (i.release.stable ? 'released' : 'pre-release') : i.noRelease ? 'private' : 'unreleased'
const q = ref('')
const nodeSel = ref<string[]>([])
const stateSel = ref<ReleaseState[]>([])
const activeFilters = computed(() => nodeSel.value.length + stateSel.value.length)
const consoles = computed(() => {
  const seen = new Map<string, string>()
  for (const i of items.value) seen.set(i.node, i.nodeName)
  return [...seen.entries()].sort((a, b) => a[1].localeCompare(b[1]))
})
const toggleNode = (n: string) => { nodeSel.value = nodeSel.value.includes(n) ? nodeSel.value.filter(x => x !== n) : [...nodeSel.value, n] }
const toggleState = (st: ReleaseState) => { stateSel.value = stateSel.value.includes(st) ? stateSel.value.filter(x => x !== st) : [...stateSel.value, st] }
const visible = computed(() => {
  const needle = q.value.trim().toLowerCase()
  return items.value.filter(i =>
    (!needle || [i.title, i.game?.title, i.name, i.path, i.nodeName].some(t => t?.toLowerCase().includes(needle)))
    && (!nodeSel.value.length || nodeSel.value.includes(i.node))
    && (!stateSel.value.length || stateSel.value.includes(releaseState(i))))
})
const counts = computed(() => Object.fromEntries(KINDS.map(k => [k.kind, all.value.filter(i => i.kind === k.kind).length])))
const loading = ref(false)
const error = ref('')
const loaded = ref(false)

let metricsFresh = false        // the next decomp metrics read runs the reports again (Refresh)

// fresh: also ask GitHub for the releases (and download counts) instead of the API's cache
async function load(fresh = false) {
  loading.value = true
  error.value = ''
  try {
    metricsFresh = fresh
    all.value = fresh ? await refreshReleases() : await listItems()
    loaded.value = true
    // A build still running (started before a reload, or in another tab): pick its console back up
    for (const it of all.value) {
      if (it.running && !isRunning(it.id)) follow(it, it.runningSend ?? undefined, true)
    }
  } catch (e) {
    error.value = `API unreachable: ${(e as Error).message}`
  } finally {
    loading.value = false
  }
}
watch(() => props.active, (on) => { if (on && !loaded.value) load() }, { immediate: true })


// ── a decomp's main metric on its row (decompMetric.ts) ──────────────────────
// Read through /homebrew/decomp, which the API caches per commit, once the tab is shown;
// Refresh runs every report again.
const metrics = ref<Record<string, Metric>>({})
let metricsFor: HomebrewItem[] | null = null
watch([kind, all], () => {
  if (kind.value !== 'decomps' || metricsFor === all.value) return
  metricsFor = all.value
  const fresh = metricsFresh
  metricsFresh = false
  for (const it of all.value.filter(i => i.kind === 'decomps' && i.hasProgress)) {
    getDecomp(it.path, fresh).then(d => {
      const m = d.progress ? mainMetric(d.progress) : null
      if (m) metrics.value = { ...metrics.value, [it.id]: m }
    }).catch(() => { /* the detail says why */ })
  }
}, { immediate: true })

const coverUrl = (it: HomebrewItem) => it.game?.listed ? catalogueApi.coverUrl(it.game.system, it.game.key) : null
const coverFailed = ref<string | null>(null)   // a cover that fails to load falls back to the console icon
const mediaLink = (it: HomebrewItem) => it.game?.listed ? `/media/${it.game.system}/${it.game.key}` : null

// A port's category is the PAIR it converts, in order: a Pico game made to run on a Mega
// Drive is not the same job as the reverse, and the two should never share a heading.
const pair = (it: HomebrewItem) => (it.origin ? it.origin + ' -> ' + it.system : '')

// node -> group (the game for mods, the pair for ports; '' otherwise) -> items.
const sections = computed(() => {
  const byNode = new Map<string, { name: string; groups: Map<string, HomebrewItem[]> }>()
  for (const it of visible.value) {
    const sec = byNode.get(it.node) ?? { name: it.nodeName, groups: new Map<string, HomebrewItem[]>() }
    const key = it.kind === 'ports' ? pair(it) : (it.group ?? '')
    sec.groups.set(key, [...(sec.groups.get(key) ?? []), it])
    byNode.set(it.node, sec)
  }
  // Inside a console the starred come first: a game whose mods you starred goes to the top,
  // and within a game the starred mods lead, then the mods that have a public build. A mod and its
  // public build (same name, same console) stay together, the mod first.
  return [...byNode.entries()].map(([node, sec]) => ({
    node, name: sec.name,
    groups: [...sec.groups.entries()]
      .map(([g, list]) => [g, families(list)] as [string, HomebrewItem[]])
      .sort(([, a], [, b]) => Number(b.some(i => i.favourite)) - Number(a.some(i => i.favourite))),
  }))
})

// A mod's public build (PUBLIC in its .env) is a subitem of the mod with the same name on the same console.
const familyKey = (it: HomebrewItem) => it.kind === 'mods' ? it.node + '\u0000' + it.title : it.id
function families(list: HomebrewItem[]): HomebrewItem[] {
  const byName = new Map<string, HomebrewItem[]>()
  for (const it of list) byName.set(familyKey(it), [...(byName.get(familyKey(it)) ?? []), it])
  const has = (f: HomebrewItem[], k: 'favourite' | 'public') => Number(f.some(i => i[k]))
  return [...byName.values()]
    .map(f => [...f].sort((a, b) => Number(a.public) - Number(b.public)))
    .sort((a, b) => has(b, 'favourite') - has(a, 'favourite') || has(b, 'public') - has(a, 'public'))
    .flat()
}
// The public builds shown as subitems: those whose mod (not public, same name and console) is listed too.
const subItems = computed(() => {
  const mods = new Set(visible.value.filter(i => i.kind === 'mods' && !i.public).map(familyKey))
  return new Set(visible.value.filter(i => i.kind === 'mods' && i.public && mods.has(familyKey(i))).map(i => i.id))
})

// ── favourites ───────────────────────────────────────────────────────────────
// Starred items (what you are working on) are pinned on top of the list, across consoles,
// and stay in their console below too. Stored with the game favourites, as Media does.
// Sorted by console, then by the name the row shows ("Game: Mod"), so a game's mods sit together.
const favName = (it: HomebrewItem) => (it.game?.title ? it.game.title + ': ' + it.title : it.title)
const favourites = computed(() => visible.value.filter(i => i.favourite)
  .sort((a, b) => a.nodeName.localeCompare(b.nodeName) || favName(a).localeCompare(favName(b))))
async function toggleFavourite(it: HomebrewItem) {
  it.favourite = !it.favourite
  try { await setFavourite(it.id, it.favourite) } catch { it.favourite = !it.favourite }
}

// ── folded consoles ──────────────────────────────────────────────────────────
// A console section folds away, so a node you are not working on stops pushing the
// others off the list. Kept per viewer (cpc.<domain>.<leaf>). Folding hides the rows and
// nothing else: what is selected stays open on the right, and a folded console says how
// many items it holds and whether something in it is building.
const FOLDED_KEY = 'cpc.homebrew.folded'
const folded = ref<string[]>([])
try { folded.value = JSON.parse(localStorage.getItem(FOLDED_KEY) || '[]') } catch { /* ignore */ }
function toggleFold(node: string) {
  folded.value = folded.value.includes(node) ? folded.value.filter(n => n !== node) : [...folded.value, node]
  try { localStorage.setItem(FOLDED_KEY, JSON.stringify(folded.value)) } catch { /* ignore */ }
}
const shown = (sec: { node: string }) => !folded.value.includes(sec.node)

// Folded games, the same way inside a console: a game with many mods folds to its heading,
// which then says how many it holds and whether one of them is building.
const FOLDED_GROUPS_KEY = 'cpc.homebrew.foldedGroups'
const foldedGroups = ref<string[]>([])
try { foldedGroups.value = JSON.parse(localStorage.getItem(FOLDED_GROUPS_KEY) || '[]') } catch { /* ignore */ }
const groupKey = (node: string, group: string) => node + '/' + group
function toggleGroup(node: string, group: string) {
  const k = groupKey(node, group)
  foldedGroups.value = foldedGroups.value.includes(k) ? foldedGroups.value.filter(g => g !== k) : [...foldedGroups.value, k]
  try { localStorage.setItem(FOLDED_GROUPS_KEY, JSON.stringify(foldedGroups.value)) } catch { /* ignore */ }
}
const groupShown = (node: string, group: string) => !group || !foldedGroups.value.includes(groupKey(node, group))
const countOf = (sec: { groups: [string, HomebrewItem[]][] }) =>
  sec.groups.reduce((n, [, list]) => n + list.length, 0)

// ── selection (URL, remembered across tabs) ──────────────────────────────────
// The URL carries the pick, but leaving the tab drops it, so the last one is kept
// in localStorage (cpc.<domain>.<leaf>) and reopened when we come back.
const SELECTED_KEY = 'cpc.homebrew.selected'
const selectedId = computed(() => {
  if (route.name !== 'homebrew') return null
  const rest = route.params.rest
  const parts = (Array.isArray(rest) ? rest : rest ? [rest] : []).filter(Boolean)
  if (!parts.length) return null
  const [node, ...tail] = parts
  return [node, kind.value, ...tail].join('/')
})
const selected = computed(() => items.value.find(i => i.id === selectedId.value) ?? null)

function open(it: HomebrewItem, replace = false) {
  // the URL is the item's id without its kind (node/kind/group/name, a port's /port included),
  // so selectedId above rebuilds exactly that id
  const [node, , ...tail] = it.id.split('/')
  const rest = [node, ...tail]
  const to = { name: 'homebrew', params: { kind: it.kind, rest } }
  if (replace) router.replace(to)
  else router.push(to)
}
// Nothing picked (or a stale URL): reopen the last pick, else the first item in list order.
watch([sections, selected, () => props.active], () => {
  if (!props.active || !loaded.value || selected.value || route.name !== 'homebrew') return
  let last: string | null = null
  try { last = localStorage.getItem(SELECTED_KEY) } catch { /* ignore */ }
  const it = items.value.find(i => i.id === last) ?? sections.value[0]?.groups[0]?.[1][0]
  if (it) open(it, true)
})

// A params file sits either in the item's own folder (show just ".env") or in its game's
// folder above it (show "<game>/.env"): the rest is the project path the header prints.
function envLabel(pp: string) {
  const base = selected.value?.path ?? ''
  if (pp.startsWith(base + '/')) return pp.slice(base.length + 1)
  const parts = pp.split('/')
  return parts.slice(-2).join('/')
}

// ── params form ───────────────────────────────────────────────────────────────
const draft = ref<Record<string, string>>({})
watch(selected, (it) => {
  draft.value = Object.fromEntries((it?.params ?? []).map(p => [p.key, p.value]))
  if (it) try { localStorage.setItem(SELECTED_KEY, it.id) } catch { /* ignore */ }
}, { immediate: true })
const dirty = computed(() => !!selected.value?.params.some(p => draft.value[p.key] !== p.value))
const saving = ref(false)
const saveError = ref('')

async function save(): Promise<boolean> {
  const it = selected.value
  if (!it || !dirty.value) return true
  saving.value = true
  saveError.value = ''
  try {
    await saveParams(it.id, draft.value)
    // reload the whole list: mods of one game share a .env, so their values changed too
    all.value = await listItems()
    return true
  } catch (e) {
    saveError.value = (e as Error).message
    return false
  } finally {
    saving.value = false
  }
}

// ── actions + terminal ────────────────────────────────────────────────────────
// How long this item's last successful build or send took, so the terminal can show a
// "~last" next to the live timer: a disc build is ten minutes of near-silence while the
// image and its EDC/ECC are written, which looks hung without a reference. Build and send
// are timed apart, since a send adds the copy to the console.
const { durations: lastRuns, remember: rememberRun } = useRunDurations('cpc.homebrew.lastMs')
const runKey = (itemId: string, node?: string | null) => itemId + ':' + (node || 'build')
const FLAVOUR_TITLE: Record<string, string> = {
  decomp: 'Decomp: C that rebuilds the game',
  disasm: 'Disassembly: assembly that rebuilds the game',
  recomp: 'Recomp: the game translated into a program for this computer',
  port: 'Port: the decomp built into a program that plays on Batocera',
}

const { openRun } = useRuns()
// What may run side by side. The API refuses the SAME item twice and nothing else, so the page
// decides the rest with lanes: a run occupies a lane, one run per lane.
//   - a build takes its GAME's lane (the mods of one game share its build folder and decomp
//     tree, so those go one at a time); other games, and other consoles, build side by side;
//   - sending an item that is already built compiles nothing, so it has a lane of its own and
//     never waits on a build;
//   - and an item that is running cannot be started again, whichever button asks.
// lane -> the run: which item, and where it is sending (null = a build).
const runs = ref<Record<string, { id: string; sendTo: string | null }>>({})
const streams: Record<string, EventSource> = {}
// When this component goes away (a hot reload while you work on it included), its streams go
// with it: the jobs carry on in the API, and the next instance reattaches to them. Left open,
// the old streams kept writing into the tabs while the new instance opened its own.
onBeforeUnmount(() => { for (const es of Object.values(streams)) es.close() })
const isRunning = (id: string) => Object.values(runs.value).some(r => r.id === id)
const runOf = (it: HomebrewItem) => Object.values(runs.value).find(r => r.id === it.id) ?? null
const lane = (it: HomebrewItem, node?: string | null) =>
  node && it.output ? it.id : it.group ? it.node + '/' + it.group : it.id
// Build, and Send when there is nothing built to send yet (it builds first): wait for the lane
const buildLocked = (it: HomebrewItem) => isRunning(it.id) || !!runs.value[lane(it)]
// Send: an item that is already built only waits for its own run
const sendLocked = (it: HomebrewItem) => isRunning(it.id) || (!it.output && !!runs.value[lane(it)])

// Build: build, publish to Lab, sync (it shows up in Media). Send: send it to the node (a
// build first only when there is none). Either way you stay on this page: a finished run
// does not navigate anywhere; the header links the game in Media for when you want it.
// Between the click and the stream the run is not in `runs` yet (the form is saved first), so the
// item and its lane are held here: a second click, or another item of the same game, in that
// gap would otherwise slip past the check and open a second tab on the same job.
const queued = new Set<string>()
async function build(node?: string) {
  const it = selected.value
  if (!it) return
  const key = lane(it, node)
  if (queued.has(it.id) || queued.has(key) || isRunning(it.id) || runs.value[key]) return
  queued.add(it.id); queued.add(key)
  try {
    if (!(await save())) return
    follow(it, node, false)
  } finally {
    queued.delete(it.id); queued.delete(key)
  }
}

// Open a terminal on the item's run. attach: follow a run that is already going (the API
// replays its console from the start); otherwise this starts it.
function follow(it: HomebrewItem, node: string | undefined, attach: boolean) {
  const target = node ? it.sendTargets.find(t => t.id === node) : null
  // One tab per item and action, reused by the next run: with no key every Build opened another
  // tab, so rebuilding the same item left a row of identically named ones behind.
  const fresh = () => ({ raw: '', ok: null as boolean | null, step: 'build', startedAt: Date.now() })
  const output = openRun(target ? `Send ${it.name} to ${target.name}` : `Build ${it.name}`,
    fresh(),
    { key: 'hb:' + runKey(it.id, node), lastMs: lastRuns.value[runKey(it.id, node)] ?? null,
      // once it ends ok: Play what it just built, the same as the item's Start button
      after: { label: 'Play', run: () => startItem(it.id) },
      // closing the tab (or Clear done) drops the finished job in the API too
      onClose: () => { forgetRun(it.id).catch(() => { /* the API may be down: nothing to drop */ }) } })
  output.value = fresh()                              // a reused tab starts a clean log, not the last run's
  const laneId = lane(it, node)
  runs.value = { ...runs.value, [laneId]: { id: it.id, sendTo: node ?? null } }
  const finish = () => {
    streams[laneId]?.close()
    delete streams[laneId]
    const rest = { ...runs.value }
    delete rest[laneId]
    runs.value = rest
  }
  const es = new EventSource(streamUrl(it.id, node, attach))
  streams[laneId] = es
  es.addEventListener('line', (e: MessageEvent) => {
    output.value = { ...output.value, raw: output.value.raw + e.data + '\n' }
  })
  es.addEventListener('step', (e: MessageEvent) => {
    output.value = { ...output.value, step: e.data }
  })
  es.addEventListener('done', (e: MessageEvent) => {
    finish()
    if (e.data === 'none') {                         // it ended before we got there
      output.value = { ...output.value, ok: null, step: 'done', raw: output.value.raw + '[finished before this page attached]' }
      load(); return
    }
    const endedAt = Date.now()
    const ok = e.data === 'ok'
    const stopped = e.data === 'failed:-15'          // SIGTERM from Stop
    output.value = {
      ...output.value, ok, endedAt, step: ok ? 'done' : stopped ? 'stopped' : 'failed',
      raw: ok ? output.value.raw : output.value.raw + (stopped ? '\n[stopped]' : `\n[${e.data}]`),
    }
    if (ok) rememberRun(runKey(it.id, node), Date.now() - output.value.startedAt)
    load()   // the build recorded a new output
  })
  es.onerror = () => {
    finish()
    if (output.value.ok === null) {
      output.value = { ...output.value, ok: false, step: 'failed', raw: output.value.raw + '\n[connection lost]' }
    }
  }
}

async function stop() {
  const it = selected.value
  // a port stops on Batocera too when no build of it runs here
  if (it && (isRunning(it.id) || it.port)) {
    try { await stopItem(it.id) } catch { /* the stream reports the outcome */ }
  }
}

// ── start the last build from its dev tree ─────────────────────────────────────
const startError = ref('')
const starting = ref(false)
async function start() {
  if (!selected.value) return
  startError.value = ''
  starting.value = true
  try { await startItem(selected.value.id) } catch (e) { startError.value = (e as Error).message } finally { starting.value = false }
}
watch(selectedId, () => { startError.value = ''; openError.value = '' })
const cardError = computed(() => startError.value || openError.value || null)

// ── open folder ───────────────────────────────────────────────────────────────
const openError = ref('')
async function openDir() {
  if (!selected.value) return
  openError.value = ''
  try { await openFolder(selected.value.id) } catch (e) { openError.value = (e as Error).message }
}

const EMPTY: Record<HomebrewKind, string> = {
  mods: 'No mods found. A mod is a folder with build.sh at nodes/local/<node>/homebrew/mods/<game>/<mod>/.',
  games: 'No games found. A game is a folder with build.sh at nodes/local/<node>/homebrew/games/<game>/.',
  tools: 'No tools found. A tool is a folder with build.sh at nodes/local/<node>/homebrew/tools/<tool>/.',
  ports: 'No ports found. A port is a folder with build.sh at nodes/local/<node>/homebrew/ports/<game>/<port>/, converting a game from another system to this one.',
  decomps: 'No disasms, decomps or recomps found. A disassembly, decomp or recomp is a folder named ...disasm, <game>-decomp or <game>-recomp at nodes/local/<node>/homebrew/mods/<game>/ whose last commit is yours; its tools/progress.py gives its levels.',
}

// Up in Favourites there is no group heading, so a port's row carries the conversion there.
// Keys, not names: it sits in the mono data type the diagram uses.
const rowMeta = (it: HomebrewItem) => (it.origin ? it.origin + ' ➡️ ' + it.system : it.name)

// The asset viewer (dc-shuriken-explorer) runs beside Pluto on the lab machine (start-pluto-lab.sh), so its link
// exists only where Pluto is reached through localhost.
const studioHere = location.hostname === 'localhost' || location.hostname.endsWith('.localhost')
function openStudio() { window.open('http://127.0.0.1:8765/', '_blank', 'noopener') }
</script>

<template>
  <div class="hb">
    <header class="hb__bar">
      <h2 class="hb__heading">Homebrew</h2>
      <UiButton v-if="studioHere" variant="secondary" title="Open the asset viewer in a new tab" @click="openStudio">Open Shuriken Studio</UiButton>
      <UiButton variant="secondary" :loading="loading" loading-text="Refreshing" title="Re-read the projects and ask GitHub for the release download counts" @click="load(true)">Refresh</UiButton>
    </header>
    <UiSubTabs
      :model-value="kind"
      :tabs="KINDS.map(k => ({ key: k.kind, label: k.label, count: counts[k.kind] ?? 0 }))"
      @update:model-value="setKind($event as HomebrewKind)"
    />

    <div class="hb__stage">
      <UiSidePanel :width="320" storage-key="cpc.homebrew.listWidth" label="list">
      <div class="hb__filters">
        <input v-model="q" class="hb__search" type="search" placeholder="Search" />
        <UiFilterMenu :count="activeFilters">
          <span class="ui-fmenu__sep">Console</span>
          <label v-for="[node, name] in consoles" :key="node">
            <input type="checkbox" :checked="nodeSel.includes(node)" @change="toggleNode(node)" /> {{ name }}
          </label>
          <template v-if="kind !== 'decomps'">
          <span class="ui-fmenu__sep">Release</span>
          <label v-for="st in STATES" :key="st.key">
            <input type="checkbox" :checked="stateSel.includes(st.key)" @change="toggleState(st.key)" /> {{ st.label }}
          </label>
          </template>
        </UiFilterMenu>
      </div>
      <nav class="hb__list">
        <div v-if="error" class="hb__state hb__state--bad">{{ error }}</div>
        <div v-else-if="loaded && !items.length" class="hb__state">{{ EMPTY[kind] }}</div>
        <div v-else-if="loaded && !visible.length" class="hb__state">Nothing matches.</div>
        <!-- what you are working on: starred items on top, across consoles -->
        <section v-if="favourites.length" class="hb__node hb__favs">
          <h4 class="hb__group"><span class="hb__group-title">Favourites</span></h4>
          <div
            v-for="it in favourites" :key="'fav-' + it.id" role="button" tabindex="0"
            class="hb__row" :class="{ 'is-open': it.id === selectedId }"
            @click="open(it)" @keydown.enter="open(it)"
          >
            <button class="hb__fav is-on" title="Unfavourite" @click.stop="toggleFavourite(it)">★</button>
            <img v-if="ICONS[it.node]" :src="ICONS[it.node]" class="hb__fav-ic" :alt="it.nodeName" :title="it.nodeName" />
            <!-- no group heading up here, so the row says what the mod patches itself. The
                 console is the icon (named in its title), spelled out only without one. -->
            <span class="hb__row-title">
              {{ favName(it) }}{{ ICONS[it.node] ? '' : ' (' + it.nodeName + ')' }}
            </span>
            <template v-if="it.kind === 'decomps'">
              <UiPill v-if="metrics[it.id]" :style="progressStyle(metrics[it.id].pct)" :title="'Main metric: ' + metrics[it.id].label">{{ metrics[it.id].pct }}</UiPill>
              <UiPill v-else-if="!it.hasProgress" tone="idle" title="No tools/progress.py">No report</UiPill>
            </template>
            <UiPill v-else-if="it.release" :tone="it.release.stable ? 'ok' : 'idle'">v{{ it.release.version }}</UiPill>
            <UiPill v-else-if="it.noRelease" tone="warn" class="hb__private" :title="'Never released: ' + it.noRelease">Private: {{ it.noRelease }}</UiPill>
            <UiPill v-else tone="idle">Unreleased</UiPill>
            <span class="hb__row-name">{{ rowMeta(it) }}</span>
            <UiStatusDot v-if="isRunning(it.id)" state="ok" title="Running" />
          </div>
        </section>
        <section v-for="sec in sections" :key="sec.node" class="hb__node" :class="{ 'is-folded': !shown(sec) }">
          <UiSectionHead
            class="hb__node-head"
            :title="sec.name" :icon="ICONS[sec.node]" :count="countOf(sec)"
            :open="shown(sec)" @toggle="toggleFold(sec.node)"
          >
            <UiStatusDot v-if="!shown(sec) && sec.groups.some(([, l]) => l.some(i => isRunning(i.id)))" state="ok" title="A build is running in here" />
          </UiSectionHead>
          <template v-if="shown(sec)">
          <template v-for="[group, list] in sec.groups" :key="group">
            <h4 v-if="group" class="hb__group hb__group--fold" role="button" tabindex="0"
                :aria-expanded="groupShown(sec.node, group)" :title="groupShown(sec.node, group) ? 'Fold' : 'Unfold'"
                @click="toggleGroup(sec.node, group)" @keydown.enter="toggleGroup(sec.node, group)">
              <span class="hb__chev" :class="{ 'is-open': groupShown(sec.node, group) }" aria-hidden="true">▸</span>
              <!-- a port's heading IS the conversion: the two consoles' own marks, in order.
                   Names only where a system has no mark to show (hover names either). -->
              <span v-if="list[0].kind === 'ports'" class="hb__group-title hb__pair">
                <img v-if="ICONS[list[0].origin ?? '']" :src="ICONS[list[0].origin!]" class="hb__pair-ic" :alt="list[0].originName ?? ''" :title="list[0].originName ?? list[0].origin ?? ''" />
                <span v-else>{{ list[0].originName ?? list[0].origin }}</span>
                <span class="hb__pair-arrow" title="converted to run on">➡️</span>
                <img v-if="ICONS[list[0].node]" :src="ICONS[list[0].node]" class="hb__pair-ic" :alt="list[0].nodeName" :title="list[0].nodeName" />
                <span v-else>{{ list[0].nodeName }}</span>
              </span>
              <span v-else class="hb__group-title">{{ list[0].game?.title ?? group }}</span>
              <template v-if="!groupShown(sec.node, group)">
                <UiStatusDot v-if="list.some(i => isRunning(i.id))" state="ok" title="A build is running in here" />
                <span class="hb__group-count">{{ list.length }}</span>
              </template>
              <span class="hb__group-dir">{{ group }}</span>
            </h4>
            <template v-if="groupShown(sec.node, group)">
            <div
              v-for="it in list" :key="it.id" role="button" tabindex="0"
              class="hb__row" :class="{ 'is-open': it.id === selectedId, 'is-sub': subItems.has(it.id) }"
              @click="open(it)" @keydown.enter="open(it)"
            >
              <button class="hb__fav" :class="{ 'is-on': it.favourite }" :title="it.favourite ? 'Unfavourite' : 'Favourite'"
                      @click.stop="toggleFavourite(it)">{{ it.favourite ? '★' : '☆' }}</button>
              <span class="hb__row-title">{{ it.kind === 'ports' && it.game ? it.game.title + ': ' + it.title : it.title }}</span>
              <UiPill v-if="it.public" tone="accent" title="PUBLIC in its .env: the build that goes out">Public</UiPill>
              <!-- a decomp has no release: it only says when there is no progress report to show -->
              <template v-if="it.kind === 'decomps'">
                <!-- which of the three it is: a decomp (C that rebuilds the game), a disassembly (assembly that does) or a
                     recomp (the game's code translated into a program for this computer) -->
                <UiPill :tone="it.flavour === 'recomp' || it.flavour === 'port' ? 'accent' : 'idle'" :title="FLAVOUR_TITLE[it.flavour ?? 'decomp']">{{ it.flavour ?? 'decomp' }}</UiPill>
                <UiPill v-if="metrics[it.id]" :style="progressStyle(metrics[it.id].pct)" :title="'Main metric: ' + metrics[it.id].label">{{ metrics[it.id].pct }}</UiPill>
                <UiPill v-else-if="!it.hasProgress && !it.port" tone="idle" title="No tools/progress.py">No report</UiPill>
              </template>
              <UiPill v-else-if="it.release" :tone="it.release.stable ? 'ok' : 'idle'">v{{ it.release.version }}</UiPill>
              <!-- never publishable (someone else's IP) reads differently from not yet released -->
              <UiPill v-else-if="it.noRelease" tone="warn" class="hb__private" :title="'Never released: ' + it.noRelease">Private: {{ it.noRelease }}</UiPill>
              <UiPill v-else tone="idle">Unreleased</UiPill>
              <span class="hb__row-name">{{ it.name }}</span>
              <UiStatusDot v-if="isRunning(it.id)" state="ok" title="Running" />
            </div>
            </template>
          </template>
          </template>
        </section>
      </nav>
      </UiSidePanel>

      <main class="hb__detail">
        <div v-if="!selected" class="hb__state" />
        <template v-else>
          <!-- a decomp that cannot build (no disc target) shows only where it is; one that can gets the
               same Build / Send header as a mod, then its levels below -->
          <template v-if="selected.kind === 'decomps' && !selected.actions.length">
          <header class="hb__dhead">
            <RouterLink v-if="mediaLink(selected) && coverUrl(selected) && coverFailed !== coverUrl(selected)" :to="mediaLink(selected)!" class="hb__dhead-cover" :title="'Open ' + selected.game?.title + ' in Media'">
              <img :src="coverUrl(selected)!" class="hb__dhead-cover-art" alt="" @error="coverFailed = coverUrl(selected)" />
            </RouterLink>
            <img v-else-if="ICONS[selected.node]" :src="ICONS[selected.node]" class="hb__dhead-ic" :alt="selected.nodeName" />
            <div class="hb__dhead-text">
              <h3 class="hb__dhead-title">{{ selected.title }}</h3>
              <div class="hb__dhead-meta">
                <span>{{ selected.nodeName }}</span>
                <template v-if="selected.game"><span aria-hidden="true">·</span>
                  <RouterLink v-if="mediaLink(selected)" :to="mediaLink(selected)!" class="hb__dhead-link">{{ selected.game.title }}</RouterLink>
                  <span v-else>{{ selected.game.title }}</span>
                </template>
                <code class="hb__path">{{ selected.path }}</code>
              </div>
            </div>
            <RomCard flat open open-title="Open the project folder" @open="openDir" />
          </header>
          </template>
          <HomebrewHead v-else
            :item="selected" :icon="ICONS[selected.node]"
            :origin-icon="selected.origin ? ICONS[selected.origin] : null"
            :cover-url="coverUrl(selected)" :media-link="mediaLink(selected)"
            :send-targets="selected.sendTargets" :send-busy="runOf(selected)?.sendTo ?? null"
            :busy="buildLocked(selected)" :send-locked="sendLocked(selected)" :building="!!runOf(selected) && !runOf(selected)?.sendTo"
            :running="isRunning(selected.id)"
            :build-title="selected.game?.listed ? 'Build, publish to Lab and sync the catalogue' : 'Build'"
            :error="cardError"
            @build="build()" @play="start" @open-output="openDir" @send="id => build(id)"
            @stop="stop" @open-dir="openDir"
          />
          <p v-if="openError" class="hb__state--bad">{{ openError }}</p>

          <section v-if="selected.params.length" class="hb__params">
            <div class="hb__params-head">
              <h3 class="hb__section">Parameters</h3>
              <!-- the header already says the project folder: name only what differs,
                   which for a mod's own .env is the file and for a game's shared one the
                   folder it is shared from -->
              <code v-for="pp in selected.paramsPaths" :key="pp" class="hb__path" :title="pp">{{ envLabel(pp) }}</code>
            </div>
            <label v-for="p in selected.params" :key="p.key" class="hb__param">
              <span class="hb__key">{{ p.key }}<UiPill v-if="p.scope === 'game'" tone="idle" class="hb__shared" title="Shared by every mod of this game">shared</UiPill></span>
              <input v-model="draft[p.key]" class="hb__input" :placeholder="p.default" spellcheck="false" />
            </label>
            <div class="hb__save">
              <span v-if="saveError" class="hb__state--bad">{{ saveError }}</span>
              <span v-else-if="dirty" class="hb__hint">Unsaved: saved automatically when you run an action</span>
              <UiButton variant="secondary" :disabled="!dirty" :loading="saving" loading-text="Saving" @click="save">Save</UiButton>
            </div>
          </section>
          <p v-else-if="selected.kind !== 'decomps'" class="hb__hint">No parameters (add a .env.sample next to build.sh to get a form here).</p>
          <HomebrewDecomp v-if="selected.kind === 'decomps'" :item="selected" />
        </template>
      </main>
    </div>

  </div>
</template>

<style scoped>
.hb { position: relative; display: flex; flex-direction: column; height: 100%; background: var(--surface-2); font-family: var(--font-sans); color: var(--text); }
.hb__bar { display: flex; align-items: center; gap: var(--sp-3); padding: var(--sp-3) var(--sp-5); background: var(--surface); border-bottom: 1px solid var(--line); flex-shrink: 0; }
.hb__heading { margin: 0 auto 0 0; font-size: 16px; font-weight: 600; }
.hb__stage { position: relative; flex: 1; min-height: 0; display: flex; }
/* search and the Filter menu above the list; the list below keeps its own scroll */
.hb__filters { flex: none; display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-3) var(--sp-4); border-bottom: 1px solid var(--line); }
.hb__search { flex: 1 1 auto; min-width: 0; font: inherit; font-size: 13px; padding: 6px 10px; border: 1px solid var(--line); border-radius: var(--r-sm); background: var(--surface); color: var(--text); }
.hb__search:focus { outline: none; border-color: var(--accent); }
.hb__list { flex: 1; min-height: 0; overflow-y: auto; padding-bottom: 96px; }   /* frame (surface, edge border) comes from UiSidePanel */
.hb__node { padding-bottom: var(--sp-3); }
.hb__node.is-folded { padding-bottom: 0; }   /* folded: the header IS the block, no gap under it */
/* The header is UiSectionHead (the Media tab's folding sections); this only frames it:
   one console per block, a line between them, the console's surface behind the title. */
.hb__node-head { background: var(--surface-2); border-bottom: 1px solid var(--line); }
.hb__node + .hb__node .hb__node-head { border-top: 1px solid var(--line); }
.hb__group { display: flex; align-items: center; gap: var(--sp-2); margin: 0; padding: var(--sp-3) var(--sp-4) var(--sp-1); font-size: 12.5px; font-weight: 600; color: var(--text); min-width: 0; }
.hb__pair { display: inline-flex; align-items: center; gap: var(--sp-2); }
.hb__pair-ic { width: 20px; height: 20px; object-fit: contain; }
.hb__pair-arrow { font-size: 11px; line-height: 1; }
.hb__group--fold { cursor: pointer; user-select: none; }
.hb__group--fold:hover .hb__group-title { color: var(--accent); }
.hb__chev { flex: none; display: inline-block; width: 10px; font-size: 10px; color: var(--text-faint); transition: transform 0.12s; }
.hb__chev.is-open { transform: rotate(90deg); }
.hb__group-count { font-family: var(--font-mono); font-size: 10.5px; font-weight: 400; color: var(--text-muted); }
.hb__group-title { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.hb__group-dir { margin-left: auto; font-family: var(--font-mono); font-size: 10.5px; font-weight: 400; color: var(--text-faint); white-space: nowrap; }
.hb__row { display: flex; align-items: baseline; gap: var(--sp-2); width: 100%; padding: 7px var(--sp-4) 7px var(--sp-5); font: inherit; text-align: left; color: var(--text); background: none; border: 0; cursor: pointer; }
.hb__row:hover { background: var(--surface-2); }
.hb__row.is-sub { padding-left: calc(var(--sp-5) + 18px); }
/* favourite toggle, as on a Media row: always there, filled when starred */
.hb__fav { border: 0; background: transparent; padding: 0; font: inherit; font-size: 12px; line-height: 1; cursor: pointer; color: var(--accent);
           width: 12px; flex: 0 0 auto; align-self: center; margin-right: calc(var(--sp-3) - var(--sp-2)); }   /* as .md__star: centred, 12px, --sp-3 to the title */
.hb__fav:not(.is-on) { color: var(--text-faint); }
.hb__fav-ic { width: 14px; height: 14px; object-fit: contain; align-self: center; flex: none; }
.hb__row.is-open { background: var(--accent-soft); }
/* "Private: Intellectual Property" is longer than the panel: let the pill clip, not the row */
.hb__private { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; display: inline-block; }
.hb__row-title { font-size: 13.5px; font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.hb__row-name { font-family: var(--font-mono); font-size: 11px; color: var(--text-faint); white-space: nowrap; margin-left: auto; }
.hb__detail { flex: 1; min-width: 0; overflow-y: auto; padding: var(--sp-5) var(--sp-5) 340px; }   /* bottom: clear of the floating terminal */
.hb__path { font-family: var(--font-mono); font-size: 11.5px; color: var(--text-faint); word-break: break-all; }
.hb__params { margin-top: var(--sp-4); padding: var(--sp-4); background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-lg); box-shadow: var(--shadow-sm); }
.hb__params-head { display: flex; align-items: baseline; flex-wrap: wrap; gap: var(--sp-3); margin-bottom: var(--sp-3); }
.hb__shared { margin-left: 6px; }
.hb__section { margin: 0; font-size: 13px; font-weight: 600; }
.hb__param { display: grid; grid-template-columns: minmax(180px, 240px) 1fr; column-gap: var(--sp-3); row-gap: 2px; align-items: center; padding: var(--sp-2) 0; border-top: 1px solid var(--line); }
.hb__key { font-family: var(--font-mono); font-size: 12px; color: var(--text); word-break: break-all; }
.hb__input { font-family: var(--font-mono); font-size: 12.5px; padding: 6px 8px; border: 1px solid var(--line); border-radius: var(--r-sm); background: var(--surface); color: var(--text); min-width: 0; }
.hb__input:focus { outline: none; border-color: var(--accent); }
.hb__save { display: flex; align-items: center; justify-content: flex-end; gap: var(--sp-3); margin-top: var(--sp-3); }
.hb__hint { font-size: 12px; color: var(--text-faint); }
.hb__state { padding: var(--sp-4) var(--sp-5); font-size: 13px; color: var(--text-muted); }
/* a decomp's header: the console mark, its name, where it is; the levels card follows */
.hb__dhead { display: flex; align-items: center; gap: var(--sp-3); padding: var(--sp-4); background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-lg); box-shadow: var(--shadow-sm); }
.hb__dhead-ic { width: 32px; height: 32px; object-fit: contain; flex: none; }
.hb__dhead-cover { display: block; flex: none; width: 120px; line-height: 0; overflow: hidden; border-radius: var(--r); box-shadow: var(--shadow); }
.hb__dhead-cover-art { display: block; width: 100%; height: auto; }
.hb__dhead-text { flex: 1; min-width: 0; }
.hb__dhead-title { margin: 0; font-size: 16px; font-weight: 600; }
.hb__dhead-meta { display: flex; align-items: baseline; flex-wrap: wrap; gap: var(--sp-2); margin-top: 2px; font-size: 12.5px; color: var(--text-muted); }
.hb__dhead-link { color: var(--accent); text-decoration: none; }
.hb__state--bad { color: var(--bad); font-size: 12.5px; }
</style>
