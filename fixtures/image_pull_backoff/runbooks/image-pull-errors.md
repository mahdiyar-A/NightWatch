# Runbook: ImagePullBackOff / ErrImagePull
Read the waiting message. `manifest unknown` means the tag does not exist in the registry (check the build pipeline). `unauthorized` means pull secret. `no such host` means registry DNS. Roll back to the previous tag to restore capacity.
