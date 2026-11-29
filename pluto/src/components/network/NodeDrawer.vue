<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { NodeData, NodeMap } from '../../composables/useNodes'
import { API_BASE } from '../../composables/useNodes'
import NodeBubble from './NodeBubble.vue'
import NodeCommand from './NodeCommand.vue'
import CopyButton from '../ui/UiCopyButton.vue'
import UiClose from '../ui/UiClose.vue'
import UiActionRow from '../ui/UiActionRow.vue'
import UiIconButton from '../ui/UiIconButton.vue'
import UiButton from '../ui/UiButton.vue'
import UiModal from '../ui/UiModal.vue'
import chatConfig from '../../../config/chat.json'
import consolesConfig from '../../../config/consoles.json'

interface Cmd  { verb: string; desc?: string; target?: string; pick?: 'node' | 'console'; multiline?: boolean; url?: string; script?: string; credit?: string }
const NODE_ACTIONS = (chatConfig.nodeActions ?? {}) as Record<string, Cmd[]>
// Canonical system list (Batocera-native names, config `systems`) for the @dropbox cloud picker.
const CONSOLES = Object.keys(consolesConfig.systems ?? {}).map(c => ({ label: c, value: c }))
const HANDLES      = (chatConfig.mentions.handles ?? {}) as Record<string, string>

const props = defineProps<{
  id:        string
  node:      NodeData
  nodes:     NodeMap
  icon?:     string
  deploying: boolean
  lastMs?:   number | null   // duration of this node's last successful deploy
  lastAt?:   number | null   // when (epoch ms) it last deployed
}>()

const emit = defineEmits<{
  close:         []
  // a native action's run, for the floating terminal (same place deploy's output goes)
  'native-run':  [payload: { action: string; title: string; lines: string[]; ok: boolean | null; startedAt: number }]
  deploy:        []
  sync:          []
  'open-smb':    []
  'open-config': []
  'open-tab':    []
}>()

// Back-up button: emit up (parent POSTs /sync/{id}); the result lands in the chat feed,
// so here we just give a brief "Started…" ack. UPLOAD ONLY -- node to cloud. Nothing
// ever writes back to a node, which is why it is not called "sync".
const syncing = ref(false)
function doSync() { emit('sync'); syncing.value = true; setTimeout(() => { syncing.value = false }, 2000) }

// SD back-up is its OWN button, not part of "Back up saves": it needs the card to be
// physically in the Pi hub, so it has a different precondition and a different failure
// mode. Shown only when the node declares an SD_LABEL.
const sdBacking = ref(false)
function doSdBackup() {
  sdBacking.value = true
  fetch(`${API_BASE}/sd/${props.id}`, { method: 'POST' })
    .catch(() => { /* the chat feed reports the outcome either way */ })
    .finally(() => setTimeout(() => { sdBacking.value = false }, 2000)) 
}

// Nothing here is gated on the ping: every action stays clickable and reports its own
// failure (the OS says so for a share that can't be reached, the API for the rest).
const unconfigured = computed(() => props.node.status === 'unconfigured')
// A node's payloads come from config/payloads.json (client, hub, ...), so the button
// stays generic -- "Deploy Pluto Node" -- rather than naming a payload. (The host
// keeps its instance label.)
const deployLabel = computed(() => props.id === 'pluto' ? 'Deploy Pluto C2' : 'Deploy Pluto Node')
// The vacuum has its own control surface — its commands live in the Dreame view.
// Both vacuum nodes open it: `dreame` (the L40 on the LAN) and `dreamehome` (its cloud).
const isVacuum = computed(() => props.id === 'dreame' || props.id === 'dreamehome')

// ── The two Pluto instances are first-class nodes ────────────────────────────
// Their drawers read by INTENT, not verb type: a "Pluto" section (the running
// dashboard's web surfaces) + a section named after the instance itself — so the
// two headers spell the node: Pluto + C2, Pluto + Lab. `selfId` is the instance
// we're viewing FROM (Lab under vite, C2 in the deployed dist), so we never offer
// to open the dashboard you're already on, and Lab tooling only shows on the Lab.
const selfId = import.meta.env.DEV ? 'lab' : 'pluto'
const isInstanceNode = computed(() => props.id === 'pluto' || props.id === 'lab')
const isSelfInstance = computed(() => props.id === selfId)
const instanceSuffix = computed(() => props.id === 'pluto' ? 'C2' : 'Lab')
const instanceHost   = computed(() => props.node.ip || window.location.hostname)
const dashUrl   = computed(() =>
  props.id === 'pluto' ? `http://${instanceHost.value}:5173`
  : props.id === 'lab' ? `http://${instanceHost.value}:5174` : '')
const dashLabel  = computed(() => props.id === 'pluto' ? 'Open Pluto C2' : 'Open Pluto Lab')
const retroUrl   = computed(() => `http://${instanceHost.value}:7700/retro`)
// The retro page is served by each instance's own API, so it IS the local/stable build.
const retroLabel = computed(() => props.id === 'lab' ? 'Open Retro Web (local)' : 'Open Retro Web (stable)')
// The zero-JS capture viewer for e-ink browsers, also served by each instance's own API.
const kindleUrl   = computed(() => `http://${instanceHost.value}:7700/kindle`)
const kindleLabel = computed(() => props.id === 'lab' ? 'Open Kindle Page (local)' : 'Open Kindle Page (stable)')
function openExternal(url: string) {
  if (url) window.open(url, '_blank', 'noopener')
}

// What fills the instance-named (C2 / Lab) section: the C2 is maintained by Deploy
// (Lab instance only); the Lab is the dev bench, so it gets the config shortcut.
const showDeploy    = computed(() => props.id === 'pluto' && props.node.deploy)
const showLabConfig = computed(() => props.id === 'lab' && isSelfInstance.value)
const instanceHasOps = computed(() => showDeploy.value || showLabConfig.value)

// Non-instance nodes keep the flat layout: their infra actions + chat commands.

// Cloud connectors have no SSH or SMB to offer -- their one useful action is "open
// the thing on the web", declared per node as WEB_URL. Trimmed to a string so the
// template can guard and pass it without a non-null assertion.
const webUrl = computed(() => (props.node.web ?? '').trim())

// The Wii is two machines in one: a Linux node (Wii-Linux: SSH deploy + SMB files) AND
// a native console (Homebrew/Nintendont: .dol flash + game library). Deploy/Files mean
// different things in each, so its drawer shows BOTH as separate sections rather than
// pretending they're one. The native side isn't built yet -- the buttons are real, and
// the API answers 'not implemented' (honest capability, not a hidden one).
const isWii = computed(() => props.id === 'wii')
const isBatocera = computed(() => props.id === 'batocera')
const nativeBusy = ref('')
const nativeNote = ref('')
const slotNo = ref('')            // the GDEMU slot the Delete button removes
watch(() => props.id, () => { nativeNote.value = '' })

// The terminal tab's name: what was done, and to which console (or card).
function nativeTitle(action: string): string {
  const on = ' on ' + props.node.name
  if (action === 'unmount-sd') return `Unmount ${props.node.sd ?? props.node.name} SD`
  if (action === 'list-sd')    return `List ${props.node.sd ?? props.node.name} SD`
  if (action === 'repair-sd')  return `Repair ${props.node.sd ?? props.node.name} SD`
  if (action === 'delete-slot') return `Delete slot ${slotNo.value} on ${props.node.sd ?? props.node.name} SD`
  if (action === 'eject-hdd')  return `Eject ${props.node.name} drive`
  if (action === 'quit-game')  return 'Quit game' + on
  if (action === 'restart-es') return 'Restart EmulationStation' + on
  if (action === 'flash')      return 'Flash Homebrew' + on
  if (action === 'games')      return 'Game Library' + on
  return action + on
}
function nativeAction(action: string, body?: object) {
  const title = nativeTitle(action)
  nativeNote.value = ''
  nativeBusy.value = action
  const startedAt = Date.now()
  // The run goes to the terminal, which says what actually happened in the API's own words
  // ("SAROO unmounted: safe to pull", "WARN SAROO is busy, still mounted", "was not mounted").
  emit('native-run', { action, title, lines: ['running ' + action + ' on ' + props.id], ok: null, startedAt })
  fetch(`${API_BASE}/native/${props.id}/${action}`, body
    ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
    : { method: 'POST' })
    .then(r => r.json())
    .then(j => {
      const lines: string[] = Array.isArray(j?.lines) ? j.lines : []
      // the API already puts its "ERROR ..." line in `lines` for some actions: once is enough
      if (j?.error && !lines.includes('ERROR ' + j.error)) lines.push('ERROR ' + j.error)
      if (!lines.length) lines.push(j?.ok ? 'done' : 'failed')
      nativeNote.value = j?.error || (j?.ok ? '' : 'failed')
      emit('native-run', { action, title, lines, ok: !!j?.ok, startedAt })
    })
    .catch(() => {
      nativeNote.value = 'API unreachable'
      emit('native-run', { action, title, lines: ['ERROR API unreachable'], ok: false, startedAt })
    })
    .finally(() => { nativeBusy.value = '' })
}

// Services a node declares for ITSELF, in its own dir (nodes/local/<id>/services.json).
// Declared where they RUN: dreampi and openjvs are both pi services.
// Fetched when the drawer opens and after an op, never polled —
// a drawer that re-queries six units over SSH on a timer would be a background job
// nobody asked for. The Refresh button is the manual re-read.
interface SvcMode { name: string; value: string }
interface Svc { id: string; unit: string; state: string; modes?: SvcMode[] }
const services     = ref<Svc[]>([])
const servicesBusy = ref('')
// `reset` only on a node change, where the previous node's services must not linger.
// A refresh keeps the list on screen and swaps it when the reply lands: emptying it
// first unmounts the whole section, the drawer shrinks, and your scroll position
// jumps to the top before the new list arrives.
function loadServices(reset = false) {
  if (reset) services.value = []
  fetch(`${API_BASE}/services/${props.id}`)
    .then(r => r.json())
    .then(j => { services.value = Array.isArray(j?.services) ? j.services : [] })
    .catch(() => { if (reset) services.value = [] })
}
watch(() => props.id, () => loadServices(true), { immediate: true })

// Each op reports into the same floating terminal as deploys and native actions, so
// "what did that do" has one home. The state shown comes back from the API, which
// re-reads the unit AFTER acting — a unit can exit 0 and still fail to stay up.
// A service that declares modes asks which one before a start or restart.
const modeAsk = ref<{ svc: Svc; op: 'start' | 'restart' } | null>(null)
function askOrRun(svc: Svc, op: 'start' | 'restart') {
  if (svc.modes?.length) modeAsk.value = { svc, op }
  else serviceOp(svc, op)
}
function pickMode(mode: SvcMode) {
  const ask = modeAsk.value
  modeAsk.value = null
  if (ask) serviceOp(ask.svc, ask.op, mode)
}
watch(() => props.id, () => { modeAsk.value = null })

function serviceOp(svc: Svc, op: 'start' | 'stop' | 'restart', mode?: SvcMode) {
  const title = `${op[0].toUpperCase()}${op.slice(1)} ${svc.id} on ${props.node.name}` + (mode ? ` (${mode.name})` : '')
  const startedAt = Date.now()
  servicesBusy.value = svc.id + ':' + op
  emit('native-run', { action: op + '-' + svc.id, title, lines: [`${op} ${svc.unit} on ${props.id}`], ok: null, startedAt })
  const query = mode ? `?mode=${encodeURIComponent(mode.value)}` : ''
  fetch(`${API_BASE}/services/${props.id}/${svc.id}/${op}${query}`, { method: 'POST' })
    .then(r => r.json())
    .then(j => {
      const lines: string[] = Array.isArray(j?.lines) ? j.lines : []
      // the API already puts its "ERROR ..." line in `lines` for some actions: once is enough
      if (j?.error && !lines.includes('ERROR ' + j.error)) lines.push('ERROR ' + j.error)
      if (j?.state) svc.state = j.state
      emit('native-run', { action: op + '-' + svc.id, title, lines, ok: !!j?.ok, startedAt })
    })
    .catch(() => {
      svc.state = 'unknown'
      emit('native-run', { action: op + '-' + svc.id, title, lines: ['ERROR API unreachable'], ok: false, startedAt })
    })
    .finally(() => { servicesBusy.value = '' })
}

// Last-deploy line — general to any deployable node (pi, pluto, the python clients).
// The pi's covers its Picos too (their flashing is a step of the pi deploy).
const hasDeployInfo = computed(() => !!props.lastAt || !!props.lastMs)
function fmtAgo(at: number | null | undefined): string {
  if (!at) return ''
  const s = Math.max(0, Math.round((Date.now() - at) / 1000))
  if (s < 60) return 'just now'
  const m = Math.round(s / 60); if (m < 60) return `${m}m ago`
  const h = Math.round(m / 60); if (h < 24) return `${h}h ago`
  return `${Math.round(h / 24)}d ago`
}
function fmtDur(ms: number | null | undefined): string {
  return ms ? `${Math.round(ms / 1000)}s` : ''
}

// Pico fleet (the Pi): each board declared in the node's .env, so you can see at a
// glance what every locally-deployed board is for and how it's managed/connected.
const picos = computed(() => props.node.picos ?? [])
// Colour HINT only, from the declared value -- never the source of the text. Anything
// unrecognized (incl. blank) styles neutral, so changing the .env value can't break it.
function deployClass(d: string) {
  const v = (d || '').toLowerCase()
  return v === 'pluto' ? 'is-pluto' : v === 'pi' ? 'is-pi' : 'is-unknown'
}

// Node commands (the chat verbs) surface here too — DRY: same chat.json registry,
// same dispatch. Each posts "@handle verb [arg]" to /messages (logged in the chat
// feed AND messages.log). The vacuum is the exception: its commands live in the tab.
const commands = computed(() => isVacuum.value ? [] : (NODE_ACTIONS[props.id] ?? []))
const handle   = computed(() => '@' + (HANDLES[props.id] ?? props.id))
const targets  = computed(() => [
  { label: 'Everyone', value: '@everyone' },
  ...Object.entries(props.nodes)
    .filter(([id, n]) => id !== 'gateway' && id !== 'cloud' && id !== 'pluto' && id !== 'lab' && id !== props.id && !n.cloud)
    .map(([id, n]) => ({ label: n.name, value: '@' + (HANDLES[id] ?? id) })),
])
function postCommand(text: string) {
  const cmd = commands.value.find(c => c.verb === 'open-link' && text.includes('open-link'))
  if (cmd?.url) window.open(cmd.url, '_blank', 'noopener')
  fetch(`${API_BASE}/messages`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
  }).catch(() => { /* best-effort; the chat feed reflects it on next poll */ })
}
</script>

<template>
  <aside class="nd" @click.stop @wheel.stop>
    <UiClose class="nd__x" title="Close" aria-label="Close" @click="emit('close')" />

    <!-- Header = the SAME bubble as the diagram (LED, OS badge, name, IP), just bigger. -->
    <header class="nd__head">
      <svg class="nd__bubble" viewBox="-60 -45 120 145" xmlns="http://www.w3.org/2000/svg">
        <NodeBubble :id="id" :node="node" :icon="icon" :is-hovered="false" :is-unconfigured="unconfigured" />
      </svg>
    </header>

    <p v-if="hasDeployInfo" class="nd__deploy-meta">
      Last deploy{{ lastAt ? ' ' + fmtAgo(lastAt) : '' }}{{ lastMs ? ' · ~' + fmtDur(lastMs) : '' }}
    </p>

    <!-- ── Instance nodes: two sections that spell the node — Pluto + (C2|Lab) ── -->
    <template v-if="isInstanceNode">
      <section class="nd__sec">
        <p class="nd__lbl">Pluto</p>
        <UiActionRow v-if="!isSelfInstance" @click="openExternal(dashUrl)">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="13" rx="2"/><path d="M8 21h8M12 17v4"/></svg>
          <span>{{ dashLabel }}</span>
          <span class="nd__ext">&#8599;</span>
        </UiActionRow>
        <UiActionRow @click="openExternal(retroUrl)">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 9h2M7 13h4"/><circle cx="16" cy="10" r="1.3"/><circle cx="16" cy="14" r="1.3"/></svg>
          <span>{{ retroLabel }}</span>
          <span class="nd__ext">&#8599;</span>
        </UiActionRow>
        <UiActionRow @click="openExternal(kindleUrl)">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2.5" width="14" height="19" rx="2"/><path d="M8.5 7h7M8.5 10.5h7M8.5 14h4"/></svg>
          <span>{{ kindleLabel }}</span>
          <span class="nd__ext">&#8599;</span>
        </UiActionRow>
      </section>

      <section v-if="instanceHasOps" class="nd__sec">
        <div class="nd__lbl-row">
          <p class="nd__lbl">{{ instanceSuffix }}</p>
          <!-- "Lab" + folder + gear reads as "Lab config dir": the section label IS
               the label, the icon (no text) is the action — open it in your IDE. -->
          <UiIconButton v-if="showLabConfig" variant="bordered" class="nd__cfg" title="Open the Lab config folder in your disk" @click="emit('open-config')">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
              <path d="M3 6A1.5 1.5 0 0 1 4.5 4.5H7.5L9 6h3.5A1.5 1.5 0 0 1 14 7.5V9"/>
              <path d="M3 6v8A1.5 1.5 0 0 0 4.5 15.5H8"/>
              <circle cx="15.5" cy="15.5" r="4.6"/>
              <circle cx="15.5" cy="15.5" r="1.4" fill="currentColor" stroke="none"/>
              <path d="M15.5 9.3v1.6M15.5 20.1v1.6M21.7 15.5h-1.6M10.9 15.5H9.3M19.9 11.1l-1.1 1.1M12.2 18.8l-1.1 1.1M19.9 19.9l-1.1-1.1M12.2 12.2l-1.1-1.1"/>
            </svg>
          </UiIconButton>
        </div>
        <UiActionRow v-if="showDeploy" :disabled="deploying" @click="emit('deploy')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l4 4M12 3l-4 4M12 3v12"/><path d="M5 21h14"/></svg>
          <span>{{ deployLabel }}</span>
          <span v-if="deploying" class="nd__act-note">Running…</span>
        </UiActionRow>
      </section>
    </template>

    <!-- ── Every other node: flat infra actions + chat commands ── -->
    <template v-else>
      <!-- The node itself: what Pluto does TO the box, not to its games or data. -->
      <section v-if="node.deploy || webUrl || isVacuum" class="nd__sec">
        <p class="nd__lbl">Node</p>
        <UiActionRow v-if="node.deploy" :disabled="deploying" @click="emit('deploy')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l4 4M12 3l-4 4M12 3v12"/><path d="M5 21h14"/></svg>
          <span>{{ deployLabel }}</span>
          <span v-if="deploying" class="nd__act-note">Running…</span>
        </UiActionRow>
        <UiActionRow v-if="webUrl" @click="openExternal(webUrl)">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18"/><path d="M12 3c2.5 2.6 3.8 5.6 3.8 9S14.5 18.4 12 21c-2.5-2.6-3.8-5.6-3.8-9S9.5 5.6 12 3z"/></svg>
          <span>Open {{ node.name }}</span>
          <span class="nd__ext">&#8599;</span>
        </UiActionRow>
        <UiActionRow v-if="isVacuum" @click="emit('open-tab')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 8h9M19 8h1M4 16h5M15 16h5"/><circle cx="15" cy="8" r="2"/><circle cx="11" cy="16" r="2"/></svg>
          <span>Open Dreame Controls</span>
          <span class="nd__arrow">&rarr;</span>
        </UiActionRow>
      </section>

      <!-- Sections are named after WHAT they act on (games, files, saves, the node),
           not "actions" -- every row here is an action. The Wii is dual-natured: its
           native side (homebrew flash, game library) isn't built, so the API says so. -->
      <section v-if="isBatocera || isWii" class="nd__sec">
        <p class="nd__lbl">Games</p>
        <template v-if="isBatocera">
          <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('quit-game')">
            <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
            <span>Quit game</span>
            <span v-if="nativeBusy === 'quit-game'" class="nd__act-note">Quitting…</span>
          </UiActionRow>
          <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('restart-es')">
            <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v6h-6"/></svg>
            <span>Restart EmulationStation</span>
            <span v-if="nativeBusy === 'restart-es'" class="nd__act-note">Restarting…</span>
          </UiActionRow>
        </template>
        <template v-if="isWii">
          <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('flash')">
            <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2L4 14h7l-1 8 9-12h-7z"/></svg>
            <span>Flash Homebrew</span>
          </UiActionRow>
          <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('games')">
            <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="2.4"/></svg>
            <span>Game Library</span>
          </UiActionRow>
        </template>
        <p v-if="nativeNote" class="nd__hint is-bad">{{ nativeNote }}</p>
      </section>

      <!-- same for a console's drive on the hub (the PS2 HDD): eject before pulling it -->
      <section v-if="node.hdd" class="nd__sec">
        <p class="nd__lbl">Drive</p>
        <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('eject-hdd')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M5 15h14l-7-9z"/><path d="M5 19h14"/></svg>
          <span>Eject drive</span>
          <span v-if="nativeBusy === 'eject-hdd'" class="nd__act-note">Ejecting…</span>
        </UiActionRow>
        <p v-if="nativeNote" class="nd__hint is-bad">{{ nativeNote }}</p>
      </section>

      <section v-if="node.folder" class="nd__sec">
        <p class="nd__lbl">Files</p>
        <UiActionRow @click="emit('open-smb')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg>
          <span>Filesystem</span>
        </UiActionRow>
      </section>

      <!-- the hub keeps a card mounted while it is in (that is what makes it browsable), so
           unmounting is a deliberate step before pulling it -->
      <section v-if="node.sd" class="nd__sec">
        <p class="nd__lbl">Card</p>
        <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('list-sd')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h9l4 4v14a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M9 11h6M9 14h6M9 17h4"/></svg>
          <span>List SD card ({{ node.sd }})</span>
          <span v-if="nativeBusy === 'list-sd'" class="nd__act-note">Reading…</span>
        </UiActionRow>
        <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('repair-sd')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.6 2.6-2.4-.6-.6-2.4z"/></svg>
          <span>Repair SD card ({{ node.sd }})</span>
          <span v-if="nativeBusy === 'repair-sd'" class="nd__act-note">Repairing…</span>
        </UiActionRow>
        <form class="nd__slot" @submit.prevent="slotNo && nativeAction('delete-slot', { slot: Number(slotNo) })">
          <label class="nd__slot-lbl" for="nd-slot">
            <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/></svg>
            <span>Delete slot</span>
          </label>
          <div class="nd__slot-row">
            <input id="nd-slot" v-model="slotNo" class="nd__slot-in" type="text" inputmode="numeric" maxlength="2" pattern="[0-9]*" placeholder="Slot number" :disabled="!!nativeBusy" />
            <UiButton variant="secondary" type="submit" :disabled="!!nativeBusy || !slotNo" :loading="nativeBusy === 'delete-slot'">Delete</UiButton>
          </div>
        </form>
        <UiActionRow :disabled="!!nativeBusy" @click="nativeAction('unmount-sd')">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h9l4 4v14a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M12 17V9M9 12l3-3 3 3"/></svg>
          <span>Unmount SD card ({{ node.sd }})</span>
          <span v-if="nativeBusy === 'unmount-sd'" class="nd__act-note">Unmounting…</span>
        </UiActionRow>
        <p v-if="nativeNote" class="nd__hint is-bad">{{ nativeNote }}</p>
      </section>

      <!-- Saves: the back-up button shows on every non-cloud node (the "usual"
           pattern); the API runs it for batocera + vmu and honestly reports the
           rest as unbuilt. -->
      <section v-if="!node.cloud" class="nd__sec">
        <p class="nd__lbl">Saves</p>
        <UiActionRow v-if="node.sd" :disabled="sdBacking" @click="doSdBackup">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 3h9l4 4v14a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M9 3v5h4"/></svg>
          <span>Back up SD card ({{ node.sd }})</span>
          <span v-if="sdBacking" class="nd__act-note">Started…</span>
        </UiActionRow>
        <UiActionRow :disabled="syncing" @click="doSync">
          <svg class="nd__ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 11a8 8 0 1 0-2.3 5.7"/><path d="M20 4v6h-6"/></svg>
          <span>Back up saves</span>
          <span v-if="syncing" class="nd__act-note">Started…</span>
        </UiActionRow>
      </section>

      <section v-if="picos.length" class="nd__sec">
        <p class="nd__lbl">Picos</p>
        <div v-for="p in picos" :key="p.chipid" class="nd__pico">
          <!-- Title = alias (human name) when set, with the chip id shown after it in
               parens (still nice to see the real id); just the chip id when no alias.
               The copy button ALWAYS copies the chip id, whatever shows. -->
          <div class="nd__pico-id">
            <span class="nd__pico-id-text" :class="{ 'is-alias': p.alias }">{{ p.alias || p.chipid }}</span>
            <span v-if="p.alias" class="nd__pico-id-sub">({{ p.chipid }})</span>
            <CopyButton :text="p.chipid" :title="'copy chip id\n' + p.chipid" />
          </div>
          <div class="nd__pico-main">
            <span class="nd__pico-role">{{ p.role || 'unassigned' }}</span>
            <span v-if="p.iface" class="nd__pico-badge is-iface" title="HID mode the board presents to the console (generic / ps3 / switch …)">{{ p.iface }}</span>
            <span class="nd__pico-badge" :class="deployClass(p.deploy)"
                  :title="p.deploy === 'pluto' ? 'Flashed by the Pluto deploy pipeline (firmware/' + p.role + '/ exists)'
                        : p.deploy === 'pi' ? 'Deployed locally on the Pi: Pluto does not flash it'
                        : 'Deploy ownership not determinable here'">
              {{ p.deploy || 'deploy?' }}
            </span>
            <span class="nd__pico-badge is-conn">{{ p.conn || 'conn?' }}</span>
            <span v-if="(p.conn || '').toLowerCase() === 'uart'" class="nd__pico-uart">{{ p.dev || 'no dev' }}<template v-if="p.baud">@{{ p.baud }}</template></span>
          </div>
        </div>
      </section>

      <section v-if="commands.length" class="nd__sec">
        <p class="nd__lbl">Commands</p>
        <NodeCommand
          v-for="c in commands" :key="c.verb"
          :handle="handle" :cmd="c" :targets="targets" :consoles="CONSOLES"
          @run="postCommand"
        />
      </section>

    </template>

    <!-- Services: OUTSIDE both branches, because a node declares its own list and any
         node may have one (the Pi carries most of them today, Pluto can carry its own). -->
    <section v-if="services.length" class="nd__sec">
      <div class="nd__lbl-row">
        <p class="nd__lbl">Services</p>
        <UiIconButton variant="bordered" class="nd__cfg" title="Re-read the service states" @click="loadServices()">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
            <path d="M20 11a8 8 0 1 0-.6 4"/><path d="M20 4v7h-7"/>
          </svg>
        </UiIconButton>
      </div>
      <div v-for="s in services" :key="s.id" class="nd__svc">
        <div class="nd__svc-head">
          <span class="nd__svc-name">{{ s.id }}</span>
          <!-- The word IS the state. The class only tints it, so the row still reads
               correctly with no colour at all. -->
          <span class="nd__svc-state" :class="'is-' + s.state">{{ s.state }}</span>
        </div>
        <div class="nd__svc-ops">
          <UiButton :disabled="servicesBusy === s.id + ':start'" @click="askOrRun(s, 'start')">Start</UiButton>
          <UiButton :disabled="servicesBusy === s.id + ':stop'" @click="serviceOp(s, 'stop')">Stop</UiButton>
          <UiButton :disabled="servicesBusy === s.id + ':restart'" @click="askOrRun(s, 'restart')">Restart</UiButton>
        </div>
      </div>
    </section>

    <UiModal v-if="modeAsk" :title="(modeAsk.op === 'start' ? 'Start ' : 'Restart ') + modeAsk.svc.id + ' in which mode?'" @close="modeAsk = null">
      <div class="nd__modes">
        <UiButton v-for="m in modeAsk.svc.modes" :key="m.value" @click="pickMode(m)">{{ m.name }}</UiButton>
      </div>
      <template #actions>
        <UiButton @click="modeAsk = null">Cancel</UiButton>
      </template>
    </UiModal>
  </aside>
</template>

<style scoped>
.nd__modes { display: flex; flex-direction: column; gap: var(--sp-2); }
.nd {
  position: absolute;
  top: 0; right: 0; bottom: 0;
  width: 300px;
  z-index: 4;
  display: flex;
  flex-direction: column;
  background: var(--surface);
  border-left: 1px solid var(--line);
  box-shadow: -8px 0 28px rgba(26, 34, 51, 0.07);
  overflow-y: auto;
  padding: 18px 18px 22px;
}
/* position only — the close look comes from UiClose */
.nd__x { position: absolute; top: 12px; right: 12px; z-index: 1; }
.nd__head { display: flex; justify-content: center; padding: 4px 0 2px; }
.nd__bubble { display: block; width: 168px; height: auto; pointer-events: none; }
.nd__deploy-meta { margin: 0; text-align: center; font-family: var(--font-mono); font-size: 11px; color: var(--text-faint); }
.nd__sec { margin-top: 18px; }
.nd__lbl { font-size: 12px; font-weight: 600; letter-spacing: 0.02em; color: var(--text-faint); margin: 0 0 10px; }
.nd__slot { display: flex; flex-direction: column; gap: 6px; margin-bottom: 8px; padding: 9px 12px; font-family: var(--font-sans); font-size: 14px; color: var(--text); background: var(--surface); border: 1px solid var(--line); border-radius: 10px; }
.nd__slot-lbl { display: flex; align-items: center; gap: 10px; }
.nd__slot-row { display: flex; align-items: center; gap: var(--sp-2); }
.nd__slot-in { flex: 1; min-width: 0; box-sizing: border-box; padding: 6px 8px; font-family: var(--font-mono); font-size: 12.5px; color: var(--text); background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-sm); }
.nd__slot-in:focus { outline: none; border-color: var(--accent); }
.nd__hint { margin: 2px 0 0; font-size: 12px; color: var(--text-faint); }
/* the action-row frame is now UiActionRow; these are the row CONTENTS */
.nd__ic { width: 18px; height: 18px; color: var(--accent); flex: 0 0 auto; }
.nd__act-note { margin-left: auto; font-size: 12px; color: var(--text-faint); }
.nd__hint.is-bad { color: var(--bad); }
.nd__arrow { margin-left: auto; color: var(--text-faint); }
.nd__ext { margin-left: auto; color: var(--text-faint); font-size: 13px; }
/* the config shortcut rides in the "Lab" section header — label + folder-gear icon
   together read as "Lab config dir". A quiet icon button, no text, no full row. */
.nd__lbl-row { display: flex; align-items: center; gap: 9px; margin-bottom: 10px; }
.nd__lbl-row .nd__lbl { margin: 0; }
/* frame is UiIconButton; just size the gear glyph */
.nd__cfg svg { width: 19px; height: 19px; flex: 0 0 auto; }

/* Pico fleet rows: one card per declared board. The chip id is the board's identity,
   so it leads in full; role + deploy ownership + connection follow as attributes. */
.nd__pico { padding: 8px 10px; margin-bottom: 8px; background: var(--surface); border: 1px solid var(--line); border-radius: 10px; }
.nd__pico-id { display: flex; align-items: center; gap: 4px; margin-bottom: 5px; }
.nd__pico-id-text { font-family: var(--font-mono); font-size: 12.5px; font-weight: 600; color: var(--text); word-break: break-all; }
/* an alias is a human NAME, not an ID -> sans + a touch larger; raw chip-id fallback stays mono. */
.nd__pico-id-text.is-alias { font-family: var(--font-sans); font-size: 13.5px; word-break: normal; }
/* the chip id shown after an alias: mono + muted, the data behind the name. */
.nd__pico-id-sub { font-family: var(--font-mono); font-size: 11px; color: var(--text-muted); word-break: break-all; }
.nd__pico-main { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 8px; }
.nd__pico-role { font-size: 13px; font-weight: 600; color: var(--text-muted); }
/* Pills: every badge carries the SAME visible border (surface-3 fill, line-strong
   border, strong text) so they read crisply in light mode too -- pluto is the one
   accent-tinted state, unknown is a dashed ghost. No more invisible off-white chips. */
.nd__pico-badge { font-size: 10px; font-weight: 700; letter-spacing: 0.04em; text-transform: uppercase; padding: 2px 7px; border-radius: 6px; border: 1px solid var(--line-strong); background: var(--surface-3); color: var(--text); }
.nd__pico-badge.is-pluto   { color: var(--accent); background: var(--accent-soft); border-color: var(--accent); }
.nd__pico-badge.is-unknown { color: var(--text-muted); background: transparent; border-style: dashed; }
/* HID mode (generic/ps3/switch): the profile the board presents to the console. */
.nd__pico-badge.is-iface { color: var(--accent); background: var(--accent-soft); border-color: var(--accent); }
.nd__pico-uart { font-family: var(--font-mono); font-size: 11px; color: var(--text-muted); }
/* Services: same card as a Pico row, so the drawer reads as one list of declared things. */
.nd__svc { padding: 8px 10px; margin-bottom: 8px; background: var(--surface); border: 1px solid var(--line); border-radius: 10px; }
.nd__svc-head { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.nd__svc-name { font-size: 13.5px; font-weight: 600; color: var(--text); }
/* The state word carries the meaning; the tint is a hint on top of it, never instead. */
.nd__svc-state { font-family: var(--font-mono); font-size: 11px; color: var(--text-muted); }
.nd__svc-state.is-active { color: var(--accent); }
.nd__svc-ops { display: flex; gap: 6px; margin-top: 8px; }
/* phone: the drawer IS the screen (fixed over the app chrome), its own close stays on top */
@media (max-width: 640px) {
  .nd { position: fixed; inset: 0; width: 100%; z-index: 50; border-left: 0; box-shadow: none; }
}
</style>
