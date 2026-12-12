use std::path::Path;

use pet_kernel::ports::ToolRegistry;
use pet_tools::HostWiring;

pub(crate) fn host_registry(workspace: &Path, wiring: HostWiring) -> ToolRegistry {
    pet_tools::registry_with_host(workspace, wiring)
}
