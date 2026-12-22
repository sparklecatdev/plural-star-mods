Keep all patch-specific settings under Settings → sparklecat's mods, alongside the other mod controls. Do not add them to the main Plural Star settings sections.

For feature, build, compatibility, or release work, read the relevant sections of `fordevs.md` before editing. Update the guide when those workflows change.

After completing and validating changes, push them and publish the appropriate release. Build and release locally when possible.

For upstream releases, verify the APK package ID before shipping. If it differs from `com.pluralspace.app`, build the matching upstream source with that package ID and adapt the patcher and compatibility pipeline to the resulting APK. Verify in-place updates preserve data and use the existing per-device signing key; never silently ship a separate app as an update.
