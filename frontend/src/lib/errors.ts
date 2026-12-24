import axios from 'axios'

/** A short, patient-friendly reason for a failed request, or null when nothing more specific is known. */
export function friendlyRequestError(error: unknown): string | null {
  if (!axios.isAxiosError(error)) return null
  if (!error.response) return 'I could not reach the server. Please check your connection and try again.'
  switch (error.response.status) {
    case 429:
      return 'You are going a little fast. Please wait a few seconds and try again.'
    case 413:
    case 422:
      return 'That was too long for me to handle. Please keep it shorter and try again.'
    default:
      return null
  }
}

/** Why the microphone could not be used, in words a patient can act on. */
export function microphoneErrorMessage(error: unknown): string {
  if (typeof navigator !== 'undefined' && !navigator.mediaDevices?.getUserMedia) {
    return 'Voice needs a secure (https) connection and a browser that can use the microphone.'
  }
  const name = (error as { name?: string } | null)?.name
  if (name === 'NotAllowedError' || name === 'SecurityError') {
    return 'The microphone is blocked. Allow it in your browser (the icon next to the address bar) and try again.'
  }
  if (name === 'NotFoundError' || name === 'OverconstrainedError') {
    return 'No microphone was found on this device.'
  }
  if (name === 'NotReadableError') {
    return 'The microphone is being used by another app. Close it and try again.'
  }
  return 'Microphone access failed. Please allow microphone access and try again.'
}
