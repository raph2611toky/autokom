/** Guides DNS issus exclusivement des paramètres publics du broker et de la réservation Django. */
import { dnsGuidePdfBytes } from './domainGuidePdf.js'

const validIPv4 = value => typeof value === 'string' && value.split('.').length === 4 &&
  value.split('.').every(part => /^\d{1,3}$/.test(part) && Number(part) <= 255 && (part === '0' || !part.startsWith('0')))
const validHost = value => typeof value === 'string' && value.length <= 253 &&
  /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(value)
export function normalizeDnsHostname(value) {
  const raw = String(value ?? '').trim().toLowerCase().replace(/\.$/, '')
  if (!raw || /[\s/:@?#%\\\[\]]/.test(raw)) throw new Error('Saisissez uniquement un nom de domaine, sans https:// ni chemin.')
  let host
  try { host = new URL(`https://${raw}`).hostname } catch { throw new Error('Nom de domaine invalide.') }
  if (!validHost(host)) throw new Error('Nom de domaine invalide.')
  return host
}
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]))
export function dnsGuideData(domain, setup) {
  const host = normalizeDnsHostname(domain?.hostname)
  const kind = domain?.domain_type || domain?.type
  const ip = setup?.ingress_ipv4
  if (!validIPv4(ip) || !['CUSTOM', 'SUBDOMAIN'].includes(kind)) throw new Error('Informations DNS officielles indisponibles. Actualisez les domaines avant de télécharger le guide.')
  const custom = kind === 'CUSTOM'
  const verify = domain?.verification
  const challenge = custom && verify?.type === 'TXT' && verify.hostname === `_autokom-challenge.${host}` && typeof verify.value === 'string' && /^autokom-verification=[A-Za-z0-9_-]{1,128}$/.test(verify.value) ? verify : null
  const records = [{ type:'A', name:host, value:ip, ttl:custom ? 300 : 120 }]
  if (challenge) records.push({ type:'TXT', name:challenge.hostname, value:challenge.value, ttl:300 })
  return { host, custom, complete:!custom || Boolean(challenge), records, notes:[] }
}
// Compatibility for consumers that display an HTML preview. Both formats use the same records.
export function dnsGuideHTML(domain, setup) {
  const guide = dnsGuideData(domain, setup)
  const rows = guide.records.map(row => `<tr><td>${esc(row.type)}</td><td>${esc(row.name)}</td><td>${esc(row.value)}</td><td>${row.ttl} s</td></tr>`).join('')
  return `<!doctype html><html lang="fr"><meta charset="utf-8"><title>Guide DNS AUTOKOM</title><h1>${esc(guide.host)}</h1><table><thead><tr><th>Type</th><th>Nom complet</th><th>Valeur</th><th>TTL</th></tr></thead><tbody>${rows}</tbody></table></html>`
}
export async function downloadDnsGuide(domain, setup, { requireComplete = false, logoUrl = '/autokom-logo.png' } = {}) {
  const guide = dnsGuideData(domain, setup)
  if (requireComplete && !guide.complete) throw new Error('Preuve TXT indisponible ou incohérente. Actualisez le domaine avant de télécharger le guide complet.')
  const file = new Blob([await dnsGuidePdfBytes(guide, { logoUrl })], { type:'application/pdf' })
  const url = URL.createObjectURL(file)
  const link = document.createElement('a')
  link.href = url
  link.download = `Guide-DNS-AUTOKOM-${guide.host}${guide.complete ? '' : '-provisoire'}.pdf`
  document.body.appendChild(link)
  link.click()
  link.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}
