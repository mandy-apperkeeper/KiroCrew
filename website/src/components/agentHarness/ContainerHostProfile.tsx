import { ExternalLink } from 'lucide-react'
import { i18nT } from '../../i18n/t'
import { CONTAINER_HOST_PROFILE_GUIDE_URL } from '../../utils/docsLink'
import { CopyCommand } from './CopyCommand'

/**
 * The fix for a `container_apparmor_userns` remedy: `kirocrew service install` cannot
 * reach the host of a container, so the reader loads the profile there and starts a
 * container that names it. The Docker guide's "Hosts that restrict user namespaces"
 * section carries the same profile and `docker run`. The old container still holds the
 * name and the port, and a rename keeps data that is not in the volume.
 */
export function ContainerHostProfile() {
  return (
    <>
      <ol className="list-decimal space-y-3 ps-5">
        <li>
          {i18nT('components.kiroPrerequisiteGate.remedy_container_apparmor_userns')}
          <CopyCommand>
            <code className="whitespace-pre">{`sudo tee /etc/apparmor.d/kirocrew-docker >/dev/null <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile kirocrew-docker flags=(unconfined) {
  userns,
}
EOF
sudo apparmor_parser -r /etc/apparmor.d/kirocrew-docker`}</code>
          </CopyCommand>
        </li>
        <li>
          {i18nT('components.kiroPrerequisiteGate.remedy_container_apparmor_start')}
          <CopyCommand>
            <code className="whitespace-pre">{`docker stop kirocrew
docker rename kirocrew kirocrew-old
curl -fsSL https://raw.githubusercontent.com/kirodotdev/KiroCrew/main/docker/seccomp/kirocrew-seccomp.json \\
  -o kirocrew-seccomp.json
docker run -d --name kirocrew \\
  -p 127.0.0.1:5476:5476 \\
  -v kirocrew-home:/home/kirocrew \\
  --security-opt apparmor=kirocrew-docker \\
  --security-opt seccomp=kirocrew-seccomp.json \\
  ghcr.io/kirodotdev/kirocrew:stable`}</code>
          </CopyCommand>
        </li>
      </ol>
      <a
        className="mt-2 inline-flex items-center gap-1.5 text-[13px] font-medium text-accent hover:underline focus-ring"
        href={CONTAINER_HOST_PROFILE_GUIDE_URL}
        rel="noopener noreferrer"
        target="_blank"
      >
        {i18nT('components.kiroPrerequisiteGate.remedy_container_apparmor_guide')}
        <ExternalLink className="lucide-inline" />
      </a>
    </>
  )
}
