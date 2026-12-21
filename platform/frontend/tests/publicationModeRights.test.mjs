import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { canUseDevSecOps, permittedPublicationMode } from '../src/services/billingApi.js'
import { toBackendConfiguration } from '../src/services/projectWorkflow.js'

const free = {plan:'free',active:false}
const pro = {plan:'pro',active:true}
const essential = {plan:'essential',active:true}
const rights = (mode,status='ACTIVE') => ({entitlement:{mode,status}})

test('new projects: only an active Pro subscription or explicit launch right enables DevSecOps',()=>{
  for (const subscription of [null,free,essential,{...pro,active:false},{...pro,launch_offer:{devsecops:false}}]) {
    assert.equal(canUseDevSecOps(subscription),false)
  }
  assert.equal(canUseDevSecOps(pro),true)
  assert.equal(canUseDevSecOps({...pro,launch_offer:{devsecops:true}}),true)
})
test('existing environments use their granted mode instead of the subscription tier',()=>{
  assert.equal(canUseDevSecOps(pro,rights('DEVOPS')),false)
  assert.equal(canUseDevSecOps(free,rights('DEVSECOPS')),true)
  assert.equal(canUseDevSecOps(pro,rights('DEVSECOPS','REVOKED')),false)
  assert.equal(canUseDevSecOps(pro,{entitlement:null}),false)
  assert.equal(canUseDevSecOps({...pro,launch_offer:{devsecops:true}},rights('DEVOPS')),true)
})
test('a legacy protected draft cannot send a forbidden mode, and permitted modes remain unchanged',()=>{
  const form={workdir:'./',branch:'main',frontendProfile:'html',environment:'production',advancedBuild:{}}
  for (const [mode,allowed,expected] of [['devsecops',false,'DEVOPS'],['devsecops',true,'DEVSECOPS'],['devops',true,'DEVOPS'],['devops',false,'DEVOPS']]) {
    assert.equal(toBackendConfiguration({...form,pipelineMode:permittedPublicationMode(mode,allowed)}).mode,expected)
  }
})
test('deployment dropdown keeps the premium option visible and disabled, with guarded save and review',()=>{
  const source=readFileSync(new URL('../src/pages/Deploy.jsx',import.meta.url),'utf8')
  assert.match(source,/<option value="devsecops" disabled=\{!devSecOpsAllowed\}>Protection renforcée/)
  assert.match(source,/<select value=\{publicationMode\} disabled=\{busy \|\| !rightsReady\}/)
  assert.equal((source.match(/verifiedDeploymentForm\(\{\.\.\.form, pipelineMode:publicationMode\}, analysis\)/g)||[]).length,2)
  assert.match(source,/projectsApi\.offers\(projectId, env\.id\)/)
  assert.match(source,/publicationMode==='devsecops'\?'Protection renforcée':'Standard'/)
  assert.match(source,/pipeline:\{mode:publicationMode,/)
})
