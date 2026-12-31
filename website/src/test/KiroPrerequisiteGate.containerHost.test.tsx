/**
 * KiroPrerequisiteGate in a container whose host restricts user namespaces: the
 * fix is a profile on that host, so the screen gives it in place of
 * `kirocrew service install`.
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { screen } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import KiroPrerequisiteGate from '../components/KiroPrerequisiteGate'
import { renderWithProviders } from './helpers'

vi.mock('../api/client', async () => ({
  ApiError: (await import('../api/apiError')).ApiError,
  api: {
    kiroPrerequisite: vi.fn(),
    kirocrewConfig: vi.fn().mockResolvedValue({ agent: { acp_backend: 'kiro' } }),
    acpBackends: vi.fn().mockResolvedValue({ backends: [] }),
  },
}))

vi.mock('../providers/adapters/acp', () => ({ clearCachedModels: vi.fn(), rereadModelsAfterSwitch: vi.fn() }))

import { api } from '../api/client'
import { status } from './KiroPrerequisiteGateTestUtils'

const dockerGuide = readFileSync(join(process.cwd(), '../docs/guides/docker.md'), 'utf8')

it('gives the host profile of the Docker guide, never service install', async () => {
  vi.mocked(api.kiroPrerequisite).mockResolvedValue(status({
    installed: true,
    sandbox_unavailable: true,
    sandbox_failure_kind: 'no_backend',
    sandbox_detail: 'unshare(CLONE_NEWNS) failed with errno 1 (EPERM)',
    sandbox_remedy: 'container_apparmor_userns',
  }))

  renderWithProviders(
    <KiroPrerequisiteGate><div>Dashboard loaded</div></KiroPrerequisiteGate>,
  )

  expect(await screen.findByText('How to fix')).toBeInTheDocument()
  expect(screen.queryByText('kirocrew service install')).not.toBeInTheDocument()
  expect(screen.queryByText(/provides no OS-level sandbox/)).not.toBeInTheDocument()
  // What a reader pastes is what the Docker guide documents.
  const profile = screen.getByText(/apparmor_parser -r/).textContent ?? ''
  expect(profile).toContain('profile kirocrew-docker')
  expect(dockerGuide).toContain(profile)
  const start = screen.getByText(/--security-opt apparmor=kirocrew-docker/).textContent ?? ''
  const [replace, download, run] = start.split(/\n(?=curl |docker run )/)
  expect(dockerGuide).toContain(download)
  expect(dockerGuide).toContain(run)
  // The old container holds the name and the port. It is kept: its data may not be in the volume.
  expect(replace).toBe('docker stop kirocrew\ndocker rename kirocrew kirocrew-old')
  const href = screen.getByRole('link', { name: /Docker guide/ }).getAttribute('href') ?? ''
  expect(href).toMatch(/docs\/guides\/docker\.md#hosts-that-restrict-user-namespaces$/)
  expect(dockerGuide).toContain('#### Hosts that restrict user namespaces')
})
