import test from 'node:test'
import assert from 'node:assert/strict'
import {detectSource} from '../src/services/sourceAnalysis.js'
import {stackProfileChoices,reconcileStackProfile} from '../src/services/stackProfileSelection.js'
import {frontendApiVariable} from '../src/services/stackDomains.js'
import {parseStackEnv,stackEnvPayload} from '../src/services/stackEnv.js'
const files=(...names)=>names.map(name=>({name,type:'file'}))
const flask=detectSource(files('requirements.txt','main.py'),null,['flask'])
const vite=detectSource(files('package.json','package-lock.json'),{dependencies:{react:'19'},devDependencies:{vite:'7'},scripts:{build:'vite build'}})
test('Flask/Flask autoselect both roles, including stale Vite profile and key',()=>{
 for(const role of ['frontend','backend']){
  assert.ok(stackProfileChoices(flask,role).includes('python_flask'))
  const state=reconcileStackProfile({profile:'vite',api_env_key:'VITE_API_URL'},flask,role)
  assert.equal(state.profile,'python_flask')
  assert.equal(state.api_env_key,'')
  assert.equal(frontendApiVariable(state.profile,'api.example.org').key,'API_URL')
 }
})
test('retains deliberate compatible choices, resets obsolete selection',()=>{
 assert.equal(reconcileStackProfile({profile:'python_wsgi',profile_selected:true,api_env_key:'BACKEND_URL'},flask,'frontend').api_env_key,'BACKEND_URL')
 assert.equal(reconcileStackProfile({profile:'python_flask',api_env_key:'API_URL'},vite,'frontend').profile,'vite')
 assert.equal(reconcileStackProfile({profile:'python_flask'},vite,'backend').profile,'')
 assert.equal(reconcileStackProfile({profile:'python_fastapi'},flask,'frontend').profile,'python_flask')
 assert.equal(frontendApiVariable('', 'api.example.org').key,'')
})
test('runtime server secrets never become public frontend build values',()=>{
 const input='DATABASE_URL=postgresql://example.invalid/db\nSUPABASE_SERVICE_ROLE_KEY=placeholder\nAPP_MODE=production'
 const rows=parseStackEnv(input,'frontend','python_flask')
 assert.deepEqual(stackEnvPayload(rows,'frontend','python_flask'),{variables:{APP_MODE:'production'},secrets:{DATABASE_URL:'postgresql://example.invalid/db',SUPABASE_SERVICE_ROLE_KEY:'placeholder'}})
 assert.throws(()=>parseStackEnv(input,'frontend','vite'))
 assert.throws(()=>parseStackEnv('VITE_API_TOKEN=placeholder','frontend','python_flask'))
 assert.throws(()=>stackEnvPayload([{key:'DATABASE_URL',value:'x',secret:false}],'frontend','python_flask'))
})
