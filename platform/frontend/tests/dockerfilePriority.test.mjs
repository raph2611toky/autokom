import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { detectSource, availableFrontendProfiles, frontendProfile, supportedFrontend, recommendFrontendCommands, folderDeploymentHint } from '../src/services/sourceAnalysis.js'
import { toBackendConfiguration, verifiedDeploymentForm, remoteProjectToForm } from '../src/services/projectWorkflow.js'
import { stackProfileChoices } from '../src/services/stackProfileSelection.js'
import { accountBillingLabel } from '../src/services/billingApi.js'
const files = (...names) => names.map(name => ({name,type:'file'}))
const form = {workdir:'./',branch:'main',pipelineMode:'devops',autoDeploy:true,advancedBuild:{}}
const atelier = detectSource(files('Dockerfile','index.html','style.css','app.js','heroku.yml'))
test('Atelier: Dockerfile takes precedence; HTML fallback remains available',()=>{
  assert.equal(frontendProfile(atelier),'dockerfile')
  assert.deepEqual(availableFrontendProfiles(atelier),['dockerfile','html'])
  assert.equal(supportedFrontend(atelier),true)
  assert.equal(recommendFrontendCommands(atelier).start,'CMD / ENTRYPOINT')
  const cfg = toBackendConfiguration(verifiedDeploymentForm(form,atelier))
  assert.equal(cfg.build_method,'DOCKERFILE')
  assert.equal(cfg.dockerfile_path,'Dockerfile')
  assert.equal(cfg.dockerfile_port,8000)
  assert.equal(cfg.runtime_type,'OTHER')
  assert.equal(cfg.build_command,'')
  assert.equal(cfg.start_command,'')
  assert.equal(cfg.auto_deploy,true)
  assert.deepEqual(cfg.settings,{})
  const fallback=toBackendConfiguration(verifiedDeploymentForm({...form,advancedBuild:{profile:'html'}},atelier))
  assert.equal(fallback.build_method,'STATIC')
  assert.equal(fallback.settings.frontend_profile,'html')
  assert.equal(Object.hasOwn(fallback,'dockerfile_port'),false)
})
test('Dockerfile exact filename, explicit port and monorepo path; no fake directory detection',()=>{
  const source=detectSource(files('dockerfile','go.mod'))
  const cfg=toBackendConfiguration(verifiedDeploymentForm({...form,workdir:'web',advancedBuild:{appPort:'3000'}},source))
  assert.equal(cfg.root_directory,'web')
  assert.equal(cfg.dockerfile_path,'dockerfile')
  assert.equal(cfg.dockerfile_port,3000)
  for(const appPort of ['','0','65536','2.5','80x']) assert.throws(()=>toBackendConfiguration(verifiedDeploymentForm({...form,advancedBuild:{appPort}},source)),/Port HTTP/)
  assert.equal(detectSource([{name:'Dockerfile',type:'dir'}]).hasDockerfile,false)
})
test('Dockerfile and Vite coexist; missing npm lock only blocks managed Vite',()=>{
  const analysis=detectSource(files('Dockerfile','package.json','vite.config.js'),{dependencies:{react:'*'},scripts:{build:'configured'}})
  assert.equal(frontendProfile(analysis),'dockerfile')
  assert.equal(toBackendConfiguration(verifiedDeploymentForm(form,analysis)).build_method,'DOCKERFILE')
  assert.throws(()=>verifiedDeploymentForm({...form,advancedBuild:{profile:'vite'}},analysis),/package-lock/)
  assert.deepEqual(stackProfileChoices(analysis,'frontend'),['vite'])
})
test('billing follows API, not compatibility plan pro or a simulated charge',()=>{
  assert.match(accountBillingLabel({plan:'free',active:false}),/Gratuit/)
  assert.match(accountBillingLabel({plan:'pro',active:true,launch_offer:{}}),/Gratuit/)
  assert.match(accountBillingLabel({plan:'pro',active:true,receipt:{}}),/aucun débit réel/)
  assert.equal(accountBillingLabel(null),'')
  const css=readFileSync(new URL('../src/styles/subscription.css',import.meta.url),'utf8')
  assert.match(css,/background:var\(--ak-surface\)/)
  assert.doesNotMatch(css,/var\(--(?:surface|text-muted|text),/)
})

test('folder browser announces the Dockerfile priority without hiding the framework',()=>{
  assert.deepEqual(folderDeploymentHint(recommendFrontendCommands(atelier)),{
    title:'Dockerfile détecté dans la racine',
    detail:'Dockerfile du dépôt · Choix par défaut · HTML / CSS / JavaScript',
  })
  const onlyDocker=detectSource(files('Dockerfile'))
  assert.equal(folderDeploymentHint(recommendFrontendCommands(onlyDocker),'web').title,'Dockerfile détecté dans web')
  const html=detectSource(files('index.html'))
  assert.deepEqual(folderDeploymentHint(recommendFrontendCommands(html)),{
    title:'HTML / CSS / JavaScript détecté dans la racine',detail:'Compatible avec la recette automatique',
  })
  const connector=readFileSync(new URL('../src/components/LiveGitHubConnector.jsx',import.meta.url),'utf8')
  assert.match(connector,/folderDeploymentHint\(recommendation, browsePath\)/)
  assert.match(connector,/\{browseAnalysis\.title\}/)
  assert.match(connector,/\{browseAnalysis\.detail\}/)
  const deploy=readFileSync(new URL('../src/pages/Deploy.jsx',import.meta.url),'utf8')
  assert.match(deploy,/currentProfile === DOCKERFILE_PROFILE && <div><Code2 size=\{17\}\/><span>Mode de publication<\/span>/)
})
