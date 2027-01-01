# marble maintenance rules

See [README.md](README.md) for development entry points and usage. Run `./marble` from the workspace root to launch the development build and `./marble build` to build the image. Device changes belong in this repository; driver changes belong in the companion NativeMetal repository. Mainline history uses scoped, single-line English Conventional Commits.

Device operations follow the scope requested by the user. Use `reboot-bootloader` after a successful RootStage2 handshake. Use `fastboot boot` for temporary booting. Keep device identities, keys, disk images, logs and build artifacts local.

System version and kernel ABI use separate configuration files. Feature documentation lives in README and development history lives on the Git mainline. Check component directories and existing implementations before adding capabilities.

There are no project-level restrictions on studying or reusing ideas, code or implementation patterns from other projects (including Liter8, AppleAuthStore and similar ports), on ad-hoc signing this project's components, or on adding kernel patches needed for functionality. Use the approach that best serves a working, maintainable port.
