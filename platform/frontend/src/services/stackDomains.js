/** Public host previews; DNS/ownership remain authoritative on the backend. */
const HOST = /^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/
export function stackHostname(input, fallback = '') {
  return String(input || fallback).trim().toLowerCase().replace(/\.$/, '')
}
export function stackHosts(frontValue, backValue, existingFront) {
  const frontend = stackHostname(frontValue, existingFront)
  const backend = stackHostname(backValue, frontend ? `backend.${frontend}` : '')
  return { frontend, backend, valid: HOST.test(frontend) && HOST.test(backend) && frontend !== backend }
}
export const serverFrontendProfile = profile => /^(python_|node_|java_|php_)/.test(profile || '')
export const validApiPath = path => typeof path === 'string' && path.length <= 128 && (path === '' || /^\/(?:[A-Za-z0-9._~-]+\/)*[A-Za-z0-9._~-]*$/.test(path)) && !path.split('/').some(part => part === '.' || part === '..')
export function frontendApiVariable(profile, backendHost, selectedKey = '', analysis = null, path = '/api') {
  if (!profile || profile === 'html') return {key:'',value:''}
  const prefix = serverFrontendProfile(profile) ? '' : profile?.startsWith('next_') ? 'NEXT_PUBLIC_' : profile === 'npm_static' ? (analysis?.framework === 'Vue' ? 'VUE_APP_' : 'REACT_APP_') : 'VITE_'
  return { key:selectedKey || `${prefix}API_URL`, value:`https://${backendHost}${path}` }
}
const ENV_NAME = /^[A-Z][A-Z0-9_]{0,99}$/
const SENSITIVE = /(?:SECRET|PASSWORD|TOKEN|PRIVATE|CREDENTIAL|API_KEY|ACCESS_KEY|SESSION|AUTH_KEY|DATABASE_URL|REDIS_URL|SERVICE_ROLE_KEY|DB_URL|DB_URI|MONGODB_URI|CONNECTION_STRING|DSN)/
const SYSTEM = /^(?:AUTOKOM_|DOCKER_|LD_|DYLD_|PYTHON|JAVA_|JDK_|NODE_|PHP_|GUNICORN_|UVICORN_|FLASK_|DJANGO_)/
export function validServerFrontendKey(key, secret = false) {
  return ENV_NAME.test(key) && (secret ? !/^(VITE_|REACT_APP_|VUE_APP_|NEXT_PUBLIC_)/.test(key) : !SENSITIVE.test(key)) && !SYSTEM.test(key) && !['PATH','HOME','PORT','USER','SHELL','ENV','BASH_ENV','IFS','CLASSPATH','BACKEND_INTERNAL_URL'].includes(key)
}
export function validFrontendApiKey(profile, key) {
  if (profile === 'html') return key === ''
  if (serverFrontendProfile(profile)) return validServerFrontendKey(key) && /(?:URL|URI|ENDPOINT|HOST|ORIGIN|API)/.test(key)
  const allowed = profile?.startsWith('next_') ? ['NEXT_PUBLIC_'] :
    profile === 'npm_static' ? ['REACT_APP_', 'VUE_APP_', 'VITE_'] : ['VITE_']
  return ENV_NAME.test(key) && allowed.some(prefix => key.startsWith(prefix) && key.length > prefix.length) &&
    !SENSITIVE.test(key) && !key.startsWith('AUTOKOM_')
}
export function validBackendOriginKey(key) {
  return ENV_NAME.test(key) && !key.startsWith(('AUTOKOM_')) && !key.startsWith('DOCKER_') &&
    !['PORT', 'NODE_ENV', 'BACKEND_INTERNAL_URL'].includes(key) &&
    !/(?:PASSWORD|SECRET|TOKEN|PRIVATE_KEY|API_KEY|DATABASE_URL|REDIS_URL|SERVICE_ROLE_KEY|DB_URL|DB_URI|MONGODB_URI|CONNECTION_STRING|DSN)/.test(key)
}
export const MANAGED_BACKEND_ENV = Object.freeze(['PORT', 'FRONTEND_ORIGIN', 'NODE_ENV', 'BACKEND_INTERNAL_URL'])
export const MANAGED_FRONTEND_API = Object.freeze(['VITE_API_URL','REACT_APP_API_URL','VUE_APP_API_URL','NEXT_PUBLIC_API_URL','API_URL','BACKEND_INTERNAL_URL','PORT'])
export function withoutManagedFields(rows, kind) {
  const forbidden = kind === 'backend' ? MANAGED_BACKEND_ENV : MANAGED_FRONTEND_API
  return (rows || []).filter(row => !forbidden.includes(row.key))
}
