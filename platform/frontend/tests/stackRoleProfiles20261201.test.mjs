import test from 'node:test'
import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import {detectSource,frontendProfile,BACKEND_PROFILES} from '../src/services/sourceAnalysis.js'
import {frontendApiVariable,validFrontendApiKey,validApiPath} from '../src/services/stackDomains.js'
import {parseStackEnv,stackEnvPayload,existingServiceKind} from '../src/services/stackEnv.js'
import {companionSuggestion} from '../src/services/serviceComposition.js'
const read = file => readFileSync(new URL(`../src/${file}`,import.meta.url),'utf8')
const files = [{name:'requirements.txt',type:'file'},{name:'main.py',type:'file'}]
test('Flask main.py, FastAPI app.py, roles indépendants',()=>{
 const flask=detectSource(files,null,['flask'])
 assert.equal(frontendProfile(flask),'python_flask')
 assert.equal(frontendProfile(detectSource([{name:'requirements.txt',type:'file'},{name:'app.py',type:'file'}],null,['fastapi'])),'python_fastapi')
 assert.equal(companionSuggestion({analysis:flask,status:'ready',sourcePath:'frontend'}),'backend')
 assert.equal(existingServiceKind({configurations:[{root_directory:'frontend',settings:{frontend_profile:'python_flask'}}]}),'frontend')
 assert.match(read('pages/StackDeploy.jsx'),/PROFILES\.frontend\.push\(\.\.\.PROFILES\.backend\)/)
})
test('URL par recette, chemin personnalisable, HTML sans fausse variable',()=>{
 for(const profile of BACKEND_PROFILES){
  assert.deepEqual(frontendApiVariable(profile,'api.example.com','',null,''),{key:'API_URL',value:'https://api.example.com'})
  assert.equal(validFrontendApiKey(profile,'BACKEND_URL'),true)
  assert.equal(validFrontendApiKey(profile,'API_TOKEN'),false)
  assert.equal(validFrontendApiKey(profile,'DOCKER_HOST'),false)
 }
 assert.equal(frontendApiVariable('npm_static','api.example.com','',{framework:'Vue'}).key,'VUE_APP_API_URL')
 assert.equal(frontendApiVariable('vite','api.example.com').key,'VITE_API_URL')
 assert.equal(frontendApiVariable('next_server','api.example.com').key,'NEXT_PUBLIC_API_URL')
 assert.deepEqual(frontendApiVariable('html','api.example.com'),{key:'',value:''})
 for(const path of ['', '/', '/api/v1','/api/']) assert.ok(validApiPath(path))
 for(const path of ['//evil','/../x','https://evil','/api?q=x','/x#y']) assert.ok(!validApiPath(path))
})
test('variables runtime non sensibles et isolation des préfixes de build',()=>{
 const rows=parseStackEnv('APP_MODE=production\nBACKEND_URL=https://example.com','frontend','python_flask')
 assert.deepEqual(stackEnvPayload(rows,'frontend','python_flask'),{variables:{APP_MODE:'production',BACKEND_URL:'https://example.com'},secrets:{}})
 for(const key of ['API_TOKEN','DATABASE_URL','LD_PRELOAD','PORT']) assert.throws(()=>parseStackEnv(`${key}=x`,'frontend','python_flask'))
 assert.throws(()=>parseStackEnv('REACT_APP_TITLE=x','frontend','vite'))
 assert.throws(()=>parseStackEnv('VITE_TITLE=x','frontend','html'))
})
test('aucune option HA visible ni environnement développement',()=>{
 const settings=read('pages/LiveProjectSettings.jsx')
 assert.doesNotMatch(settings,/highAvailabilityStatus|Disponibilité et réplicas GCP/)
 assert.doesNotMatch(read('pages/Deploy.jsx'),/<option value="development">/)
 assert.match(read('pages/StackDeploy.jsx'),/high_availability_requested:false/)
 assert.doesNotMatch(read('pages/StackDeploy.jsx'),/haute disponibilité|réplicas GCP/i)
})
