/** Small text-only PDF writer for DNS records. Standard PDF fonts, no network,
 * browser print dialog, external scripts or additional npm dependencies.
 * All streams and object offsets are ASCII bytes (WinAnsi via octal escapes).
 */
const literal = value => String(value).replace(/[\u2018\u2019]/g, "'").replace(/[\u2013\u2014]/g, '-')
  .split('').map(c => {
    const n = c.charCodeAt(0)
    if (n > 255 || n < 32) return '?'
    if (n > 126) return '\\' + n.toString(8).padStart(3, '0')
    return /[()\\]/.test(c) ? '\\' + c : c
  }).join('')
function wrap(text, max) {
  const lines = []
  let line = ''
  for (let word of String(text).split(/\s+/)) {
    if (!word) continue
    if (line && line.length + word.length + 1 > max) { lines.push(line); line = '' }
    while (word.length > max) { lines.push(word.slice(0,max)); word = word.slice(max) }
    if (word) line += (line ? ' ' : '') + word
  }
  if (line) lines.push(line)
  return lines
}
export function dnsGuidePdfBytes(guide) {
  const pages = []
  let commands = [], y = 0
  const text = (value,x,baseline,size=11,font='F1',color='0.12 0.16 0.21') => commands.push(`${color} rg BT /${font} ${size} Tf 1 0 0 1 ${x} ${baseline} Tm (${literal(value)}) Tj ET`)
  const line = (x1,y1,x2,y2) => commands.push(`0.86 0.88 0.90 RG 0.7 w ${x1} ${y1} m ${x2} ${y2} l S`)
  const finish = () => {
    line(44,48,551,48)
    text('AUTOKOM  /  Guide DNS',44,31,9,'F1','0.35 0.39 0.44')
    text(`Page ${pages.length + 1}`,506,31,9,'F1','0.35 0.39 0.44')
    pages.push(commands.join('\n') + '\n')
  }
  const start = () => {
    commands = []
    commands.push('0.87 0.38 0.13 rg 44 787 44 4 re f')
    text('AUTOKOM',44,768,12,'F2','0.65 0.27 0.08')
    text('Configuration DNS',44,735,25,'F2')
    y = 709
  }
  const ensure = height => { if (y - height < 65) { finish(); start() } }
  const paragraph = (value, font='F1', size=11) => {
    for (const valueLine of wrap(value, 77)) {
      ensure(18); text(valueLine,44,y,size,font); y -= 16
    }
    y -= 7
  }
  start()
  paragraph(guide.host,'F3',10.5)
  paragraph(guide.custom ? (guide.complete ? 'Domaine personnalisé - enregistrements à créer chez votre fournisseur DNS.' : 'Guide provisoire - le TXT sera fourni après réservation du domaine.') : 'Sous-domaine géré automatiquement par AUTOKOM.')
  for (const row of guide.records) {
    const names = wrap(row.name,76), values = wrap(row.value,94)
    const height = 83 + 14*(names.length + values.length)
    ensure(height + 14)
    commands.push(`0.96 0.97 0.98 rg 44 ${y-height} 507 ${height} re f`)
    text(`TYPE : ${row.type}     TTL : ${row.ttl} s`,56,y-19,12,'F2')
    text(row.mode,56,y-35,10,'F1','0.35 0.39 0.44')
    text('Nom / hôte (complet)',56,y-53,10,'F2')
    let offset = y-67
    for (const name of names) { text(name,56,offset,10.5,'F3'); offset -=14 }
    text('Valeur / cible',56,offset,10,'F2'); offset -= 14
    for (const value of values) { text(value,56,offset,value.length <= 76 ? 10.5 : 8.5,'F3'); offset -=14 }
    y -= height+14
  }
  ensure(36)
  text('Configuration et activation',44,y,15,'F2'); y -= 23
  for (const note of guide.notes) paragraph(note)
  paragraph('Paramètres publics au moment du téléchargement. Si l’adresse ingress change, générez un nouveau guide.')
  finish()
  const objects = ['', '', '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>', '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>', '<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>']
  const kids = []
  for (const stream of pages) {
    const page = objects.length+1, content = page+1
    kids.push(`${page} 0 R`)
    objects.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> /Contents ${content} 0 R >>`)
    objects.push(`<< /Length ${stream.length} >>\nstream\n${stream}endstream`)
  }
  objects[0] = '<< /Type /Catalog /Pages 2 0 R >>'
  objects[1] = `<< /Type /Pages /Kids [${kids.join(' ')}] /Count ${kids.length} >>`
  let pdf = '%PDF-1.4\n', offsets = [0]
  objects.forEach((obj,index) => { offsets.push(pdf.length); pdf += `${index+1} 0 obj\n${obj}\nendobj\n` })
  const xref = pdf.length
  pdf += `xref\n0 ${offsets.length}\n0000000000 65535 f \n` + offsets.slice(1).map(o=>`${String(o).padStart(10,'0')} 00000 n \n`).join('')
  pdf += `trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`
  return new TextEncoder().encode(pdf)
}
