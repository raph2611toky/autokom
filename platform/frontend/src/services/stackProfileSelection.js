import { managedFrontendProfile, BACKEND_PROFILES, availableFrontendProfiles, DOCKERFILE_PROFILE } from './sourceAnalysis.js'
import { frontendApiVariable, validFrontendApiKey, serverFrontendProfile } from './stackDomains.js'
import { stackOutputDirectory } from './stackEnv.js'

// The role does not decide the framework. Only the source and approved recipes do.
export function stackProfileChoices(analysis, kind) {
  const candidates = availableFrontendProfiles(analysis).filter(p => p !== DOCKERFILE_PROFILE)
  return kind === 'backend' ? candidates.filter(p => BACKEND_PROFILES.includes(p)) : candidates
}
export function reconcileStackProfile(data, analysis, kind) {
  const choices = stackProfileChoices(analysis, kind)
  const guessed = managedFrontendProfile(analysis)
  const explicit = data.profile_selected === true || (guessed === 'next_server' && data.profile === 'next_export')
  const profile = choices.includes(data.profile) && (data.profile === guessed || explicit) ? data.profile : choices.includes(guessed) ? guessed : choices[0] || ''
  const currentKey = data.api_env_key || ''
  const oldDefault = frontendApiVariable(data.profile, '', '', analysis).key
  const newDefault = frontendApiVariable(profile, '', '', analysis).key
  // Old generated Vite key must never be carried into a server recipe. Preserve
  // deliberately chosen compatible names, not stale defaults from a different build.
  const stalePublicDefault = serverFrontendProfile(profile) && /^(VITE_|REACT_APP_|VUE_APP_|NEXT_PUBLIC_)API_URL$/.test(currentKey)
  const api_env_key = kind === 'frontend' && profile && currentKey && !stalePublicDefault &&
    validFrontendApiKey(profile,currentKey) && !(data.profile !== profile && currentKey === oldDefault && oldDefault !== newDefault)
    ? currentKey : ''
  return {...data, profile, api_env_key,
    output_directory:stackOutputDirectory(profile, data.profile===profile ? data.output_directory : analysis?.framework==='Vue'?'dist':'build', kind)}
}
