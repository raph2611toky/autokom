/** Démonstration explicite : aucun débit, aucun numéro de carte accepté. */
import { api } from './api.js'
const uuid = value => {
  if (typeof value !== 'string' || !/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value)) throw new TypeError('Identifiant invalide.')
  return value
}
export function accountBillingLabel(subscription) {
  if (!subscription) return ''
  if (subscription.launch_offer || subscription.plan === 'free' || !subscription.active) return 'Gratuit — aucun paiement requis'
  if (subscription.receipt) return 'Abonnement de démonstration — aucun débit réel'
  return 'Facturation non confirmée'
}
export const billingApi = Object.freeze({
  account: () => api.get('/billing/account/'),
  accountCheckout: (plan, period, key) => {
    if (!['essential', 'pro'].includes(plan) || !['monthly', 'annual'].includes(period)) throw new TypeError('Offre ou période invalide.')
    return api.post('/billing/account/checkout/', { plan, period, idempotency_key: uuid(key) })
  },
  availability: () => api.get('/billing/sandbox/availability/'),
  subscription: (projectId, envId) => api.get(`/projects/${uuid(projectId)}/environments/${uuid(envId)}/billing/sandbox/subscription/`),
  checkout: (projectId, envId, plan, period, idempotencyKey) => {
    if (!['essential','pro'].includes(plan) || !['monthly','annual'].includes(period)) throw new TypeError('Formule ou période invalide.')
    return api.post(`/projects/${uuid(projectId)}/environments/${uuid(envId)}/billing/sandbox/checkout/`, {
      plan, period, idempotency_key: uuid(idempotencyKey),
    })
  },
})
