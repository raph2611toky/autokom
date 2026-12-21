import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { detectSource, frontendProfile, managedProfileOnDockerToggle } from '../src/services/sourceAnalysis.js'
import { verifiedDeploymentForm, toBackendConfiguration, saveRemoteProject } from '../src/services/projectWorkflow.js'
import { dnsGuideData, normalizeDnsHostname, downloadDnsGuide } from '../src/services/domainGuide.js'
import { dnsGuidePdfBytes } from '../src/services/domainGuidePdf.js'
const files = (...names) => names.map(name=>({name,type:'file'}))
const atelier = detectSource(files('Dockerfile','index.html','app.js'))
const form = {workdir:'./',branch:'main',pipelineMode:'devops',environment:'production',advancedBuild:{}}
const host = 'www.example.org'
const setup = {ingress_ipv4:'203.0.113.19'}
const domain = {hostname:host,domain_type:'CUSTOM',verification:{type:'TXT',hostname:`_autokom-challenge.${host}`,value:`autokom-verification=${'a'.repeat(64)}`}}

test('Dockerfile checkbox uses managed recipe only when checked; uncheck restores Dockerfile',()=>{
  assert.equal(frontendProfile(atelier),'dockerfile')
  const profile=managedProfileOnDockerToggle(atelier,true,'dockerfile')
  assert.equal(profile,'html')
  assert.equal(toBackendConfiguration(verifiedDeploymentForm({...form,advancedBuild:{profile}},atelier)).build_method,'STATIC')
  assert.equal(managedProfileOnDockerToggle(atelier,false,profile),'dockerfile')
  assert.equal(managedProfileOnDockerToggle(detectSource(files('Dockerfile')),true,'dockerfile'),'dockerfile')
  const missingLock=detectSource(files('Dockerfile','package.json','vite.config.js'),{dependencies:{react:'*'},scripts:{build:'vite build'}})
  assert.equal(managedProfileOnDockerToggle(missingLock,true,'dockerfile'),'dockerfile')
  const page=readFileSync(new URL('../src/pages/Deploy.jsx',import.meta.url),'utf8')
  assert.match(page,/type="checkbox" checked=\{ignoreDockerfile\}/)
  assert.match(page,/publicationProfiles\.length > 1/)
  assert.match(page,/aria-invalid=\{Boolean\(domainFieldError\)\}/)
})

test('custom DNS PDF uses actual A and unique TXT with a concise layout', async()=>{
  const guide=dnsGuideData(domain,setup)
  assert.equal(guide.complete,true)
  assert.deepEqual(guide.records.map(({type,name,value,ttl})=>({type,name,value,ttl})),[
    {type:'A',name:host,value:setup.ingress_ipv4,ttl:300},
    {type:'TXT',name:domain.verification.hostname,value:domain.verification.value,ttl:300},
  ])
  assert.match(guide.notes.join(' '),/HTTP-01/) // HTML guide keeps its original information
  const pdf=Buffer.from(await dnsGuidePdfBytes(guide)).toString('ascii')
  assert.match(pdf,/^%PDF-1\.4/)
  assert.match(pdf,/203\.0\.113\.19/)
  assert.match(pdf,/_autokom-challenge\.www\.example\.org/)
  assert.match(pdf,/TTL : 300 s/)
  assert.doesNotMatch(pdf,/Configuration et activation|HTTP-01|TTL conseill|Param.tres publics/)
  assert.match(pdf,/DNS uniquement/)
  assert.ok(pdf.includes(domain.verification.value))
  const xref=Number(pdf.match(/startxref\n(\d+)/)[1]);assert.equal(pdf.slice(xref,xref+4),'xref')
  const offsets=pdf.slice(xref).match(/\d{10} 00000 n /g)
  offsets.forEach((entry,i)=>assert.ok(pdf.slice(Number(entry.slice(0,10))).startsWith(`${i+1} 0 obj`)))
  assert.equal(dnsGuideData({...domain,verification:undefined},setup).complete,false)
  assert.equal(dnsGuideData({...domain,verification:{...domain.verification,hostname:'wrong.example.org'}},setup).complete,false)
  assert.throws(()=>dnsGuideData(domain,{}))
  assert.equal(normalizeDnsHostname(' WWW.Example.ORG. '),host)
  assert.equal(normalizeDnsHostname('exemple.fr'),'exemple.fr')
  for(const bad of ['https://example.org','example.org/path','example.org:443','127.0.0.1','x..org','a'.repeat(64)+'.org']) assert.throws(()=>normalizeDnsHostname(bad))
})

test('download creates a real PDF Blob and filename, without HTML printing',async()=>{
  const originalDocument=globalThis.document, originalCreate=URL.createObjectURL, originalRevoke=URL.revokeObjectURL
  let blob, link
  try {
    URL.createObjectURL=file=>{blob=file;return 'blob:test'};URL.revokeObjectURL=()=>{}
    globalThis.document={createElement:()=>link={click(){this.clicked=true},remove(){}},body:{appendChild(){}}}
    await downloadDnsGuide(domain,setup)
    assert.equal(blob.type,'application/pdf');assert.equal(link.download,`Guide-DNS-AUTOKOM-${host}.pdf`);assert.equal(link.clicked,true)
    assert.equal(Buffer.from(await blob.arrayBuffer()).subarray(0,5).toString(),'%PDF-')
  } finally {globalThis.document=originalDocument;URL.createObjectURL=originalCreate;URL.revokeObjectURL=originalRevoke}
})

test('saved project adds its selected custom domain exactly once without deploying',async()=>{
  const project='11111111-1111-4111-8111-111111111111', env='22222222-2222-4222-8222-222222222222', cfg='33333333-3333-4333-8333-333333333333'
  const base=`/api/projects/${project}/environments/${env}`, calls=[]
  const oldFetch=globalThis.fetch, oldDocument=globalThis.document
  let registered=false
  globalThis.document={cookie:'csrftoken=test'}
  globalThis.fetch=async(path,options)=>{
    calls.push([options.method,path]);let data
    if(path===`/api/projects/${project}/environments/`) data={environments:[{id:env,kind:'PRODUCTION'}]}
    else if(path===`${base}/domains/`) data={domains:registered?[domain]:[],dns_setup:setup}
    else if(path===`${base}/domains/create/`){assert.deepEqual(JSON.parse(options.body),{hostname:host,domain_type:'CUSTOM'});registered=true;data={domain}}
    else if(path===`${base}/configurations/offers/`) data={entitlement:{}}
    else if(path===`${base}/configurations/`) data={configurations:[]}
    else if(path===`${base}/configurations/create/`) data={configuration:{id:cfg}}
    else throw new Error(`Unexpected request ${path}`)
    return {ok:true,status:200,json:async()=>({success:true,data,errors:null})}
  }
  try {
    const values={...form,backendProjectId:project,backendEnvironmentId:env,domainMode:'custom',domain:'WWW.Example.ORG.'}
    await saveRemoteProject(values);await saveRemoteProject(values)
    assert.equal(calls.filter(([,path])=>path.endsWith('/domains/create/')).length,1)
    assert.equal(calls.some(([,path])=>/deployments\/launch|domains\/.*\/verify/.test(path)),false)
  }finally{globalThis.fetch=oldFetch;globalThis.document=oldDocument}
})
