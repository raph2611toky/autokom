/** Small PDF writer for DNS records with an optional AUTOKOM logo.
 * No external scripts or runtime dependencies.
 */
const encoder = new TextEncoder()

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
    while (word.length > max) { lines.push(word.slice(0, max)); word = word.slice(max) }
    if (word) line += (line ? ' ' : '') + word
  }
  if (line) lines.push(line)
  return lines
}

function concatBytes(chunks) {
  const total = chunks.reduce((sum, chunk) => sum + chunk.length, 0)
  const result = new Uint8Array(total)
  let offset = 0
  for (const chunk of chunks) {
    result.set(chunk, offset)
    offset += chunk.length
  }
  return result
}

function textBytes(value) {
  return encoder.encode(value)
}

async function loadLogoAsset(url = '/autokom-logo.png') {
  if (typeof document === 'undefined' || typeof Image === 'undefined' || typeof window === 'undefined') return null
  try {
    const image = await new Promise((resolve, reject) => {
      const img = new Image()
      img.decoding = 'async'
      img.onload = () => resolve(img)
      img.onerror = () => reject(new Error('logo-load-failed'))
      img.src = url
    })
    const max = 128
    const ratio = Math.min(max / image.naturalWidth, max / image.naturalHeight, 1)
    const width = Math.max(1, Math.round(image.naturalWidth * ratio))
    const height = Math.max(1, Math.round(image.naturalHeight * ratio))
    const canvas = document.createElement('canvas')
    canvas.width = width
    canvas.height = height
    const ctx = canvas.getContext('2d', { alpha: false })
    if (!ctx || typeof canvas.toDataURL !== 'function') return null
    ctx.fillStyle = '#ffffff'
    ctx.fillRect(0, 0, width, height)
    ctx.drawImage(image, 0, 0, width, height)
    const base64 = canvas.toDataURL('image/jpeg', 0.92).split(',')[1]
    if (!base64) return null
    const bytes = Uint8Array.from(atob(base64), char => char.charCodeAt(0))
    return { width, height, bytes }
  } catch {
    return null
  }
}

export async function dnsGuidePdfBytes(guide, { logoUrl = '/autokom-logo.png' } = {}) {
  const logo = await loadLogoAsset(logoUrl)
  const pages = []
  let commands = []
  let y = 0
  const imageName = logo ? 'Im1' : ''
  const text = (value, x, baseline, size = 11, font = 'F1', color = '0.12 0.16 0.21') => {
    commands.push(`${color} rg BT /${font} ${size} Tf 1 0 0 1 ${x} ${baseline} Tm (${literal(value)}) Tj ET`)
  }
  const line = (x1, y1, x2, y2) => commands.push(`0.86 0.88 0.90 RG 0.7 w ${x1} ${y1} m ${x2} ${y2} l S`)
  const finish = () => {
    line(44, 48, 551, 48)
    text('Guide DNS AUTOKOM', 44, 31, 9, 'F1', '0.35 0.39 0.44')
    text(`Page ${pages.length + 1}`, 506, 31, 9, 'F1', '0.35 0.39 0.44')
    pages.push(commands.join('\n') + '\n')
  }
  const start = () => {
    commands = []
    commands.push('0.87 0.38 0.13 rg 44 800 58 4 re f')
    if (logo) {
      const scale = 42 / Math.max(logo.width, logo.height)
      const width = (logo.width * scale).toFixed(2), height = (logo.height * scale).toFixed(2)
      commands.push(`q ${width} 0 0 ${height} 44 748 cm /${imageName} Do Q`)
      text('AUTOKOM', 96, 766, 12, 'F2', '0.65 0.27 0.08')
    } else {
      text('AUTOKOM', 44, 766, 12, 'F2', '0.65 0.27 0.08')
    }
    text('Configuration DNS', 44, 715, 25, 'F2')
    y = 686
  }
  const ensure = height => { if (y - height < 82) { finish(); start() } }
  const paragraph = (value, font = 'F1', size = 11, max = 77, color = '0.35 0.39 0.44') => {
    for (const lineValue of wrap(value, max)) {
      ensure(18)
      text(lineValue, 44, y, size, font, color)
      y -= 16
    }
    y -= 6
  }

  start()
  paragraph(guide.host, 'F3', 11, 72, '0.30 0.34 0.40')
  paragraph(guide.custom
    ? (guide.complete ? 'Enregistrements DNS à créer chez votre fournisseur.' : 'Guide provisoire : preuve TXT indisponible.')
    : 'Sous-domaine géré automatiquement par AUTOKOM.', 'F1', 11, 80, '0.35 0.39 0.44')

  for (const row of guide.records) {
    const names = wrap(row.name, 74)
    const values = wrap(row.value, 92)
    const height = 100 + 14 * (Math.max(0, names.length - 1) + Math.max(0, values.length - 1))
    ensure(height + 14)
    commands.push(`0.96 0.97 0.98 rg 44 ${y - height} 507 ${height} re f`)
    text(`TYPE : ${row.type}     TTL : ${row.ttl} s`, 56, y - 20, 12, 'F2')
    if (row.type === 'A' && row.mode) text(row.mode, 275, y - 20, 10, 'F1', '0.35 0.39 0.44')
    text('Nom / hôte', 56, y - 40, 10, 'F2')
    let offset = y - 54
    for (const lineValue of names) { text(lineValue, 56, offset, 10.5, 'F3'); offset -= 14 }
    text('Valeur / cible', 56, offset, 10, 'F2'); offset -= 14
    for (const lineValue of values) {
      text(lineValue, 56, offset, lineValue.length <= 72 ? 10.5 : 8.5, 'F3')
      offset -= 14
    }
    y -= height + 16
  }

  finish()

  const objects = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Courier /Encoding /WinAnsiEncoding >>',
  ]
  const imageObjectId = logo ? objects.length + 1 : null
  if (logo) objects.push({ binaryStream: true, dict: `<< /Type /XObject /Subtype /Image /Width ${logo.width} /Height ${logo.height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${logo.bytes.length} >>`, bytes: logo.bytes })

  const kids = []
  for (const stream of pages) {
    const page = objects.length + 1
    const content = page + 1
    kids.push(`${page} 0 R`)
    const xobject = imageObjectId ? ` /XObject << /${imageName} ${imageObjectId} 0 R >>` : ''
    objects.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >>${xobject} >> /Contents ${content} 0 R >>`)
    objects.push(`<< /Length ${stream.length} >>\nstream\n${stream}endstream`)
  }
  objects[1] = `<< /Type /Pages /Kids [${kids.join(' ')}] /Count ${kids.length} >>`

  const chunks = [textBytes('%PDF-1.4\n')]
  const offsets = [0]
  let length = chunks[0].length
  for (let index = 0; index < objects.length; index += 1) {
    offsets.push(length)
    const header = textBytes(`${index + 1} 0 obj\n`)
    chunks.push(header)
    length += header.length
    const obj = objects[index]
    if (typeof obj === 'string') {
      const body = textBytes(obj)
      chunks.push(body)
      length += body.length
    } else if (obj?.binaryStream) {
      const head = textBytes(`${obj.dict}\nstream\n`)
      const tail = textBytes('\nendstream')
      chunks.push(head, obj.bytes, tail)
      length += head.length + obj.bytes.length + tail.length
    }
    const end = textBytes('\nendobj\n')
    chunks.push(end)
    length += end.length
  }
  const xref = length
  const xrefText = 'xref\n0 ' + offsets.length + '\n0000000000 65535 f \n' + offsets.slice(1).map(offset => `${String(offset).padStart(10, '0')} 00000 n \n`).join('') +
    `trailer\n<< /Size ${offsets.length} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`
  chunks.push(textBytes(xrefText))
  return concatBytes(chunks)
}
