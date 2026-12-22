package dev.sparklecat.pluralmods;

import com.android.apksig.*;
import org.junit.*;
import static org.junit.Assert.*;
import java.io.*;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.security.*;
import java.security.cert.X509Certificate;
import java.util.*;
import java.util.zip.*;

public class ApkPatcherTest {
    private File temp;
    @Before public void setup() throws Exception { temp = Files.createTempDirectory("plural-mods-test").toFile(); }
    @After public void cleanup() throws Exception {
        try (var paths = Files.walk(temp.toPath())) { paths.sorted(Comparator.reverseOrder()).forEach(p -> p.toFile().delete()); }
    }
    @Test public void rejectsUnknownApkWithoutPublishingOutput() throws Exception {
        File input = new File(temp, "bad.apk"), output = new File(temp, "out.apk");
        Files.write(input.toPath(), "unknown APK".getBytes(StandardCharsets.UTF_8));
        try { ApkPatcher.patch(input, output, () -> null, () -> null, null, note -> {}); fail("must reject"); }
        catch (IOException expected) { assertTrue(expected.getMessage().contains("does not match")); }
        assertFalse(output.exists());
    }
    @Test public void replacesOnlyBundleAndOldSignatureFiles() throws Exception {
        File input = new File(temp, "input.zip"), output = new File(temp, "out.zip");
        try (ZipOutputStream zip = new ZipOutputStream(new FileOutputStream(input))) {
            for (String name : List.of(ApkPatcher.BUNDLE, "META-INF/CERT.RSA", "META-INF/CERT.SF", "META-INF/MANIFEST.MF", "META-INF/LICENSE", "classes.dex", "resources.arsc", "lib/x86_64/libexample.so")) {
                ZipEntry entry = new ZipEntry(name); byte[] bytes = name.getBytes(StandardCharsets.UTF_8);
                if (name.equals("resources.arsc") || name.endsWith(".so")) {
                    CRC32 crc = new CRC32(); crc.update(bytes);
                    entry.setMethod(ZipEntry.STORED); entry.setSize(bytes.length); entry.setCrc(crc.getValue());
                }
                zip.putNextEntry(entry); zip.write(bytes); zip.closeEntry();
            }
        }
        ApkPatcher.rewrite(input, output, () -> new ByteArrayInputStream("new bundle".getBytes(StandardCharsets.UTF_8)));
        try (ZipFile zip = new ZipFile(output)) {
            assertNull(zip.getEntry("META-INF/CERT.RSA")); assertNull(zip.getEntry("META-INF/CERT.SF")); assertNull(zip.getEntry("META-INF/MANIFEST.MF"));
            assertNotNull(zip.getEntry("META-INF/LICENSE"));
            assertEquals("new bundle", new String(zip.getInputStream(zip.getEntry(ApkPatcher.BUNDLE)).readAllBytes(), StandardCharsets.UTF_8));
            for (String name : List.of("classes.dex", "resources.arsc", "lib/x86_64/libexample.so"))
                assertEquals(name, new String(zip.getInputStream(zip.getEntry(name)).readAllBytes(), StandardCharsets.UTF_8));
        }
        // Inspect local header offsets: stored resources stay installable, libraries keep page alignment.
        try (RandomAccessFile file = new RandomAccessFile(output, "r")) {
            byte[] bytes = Files.readAllBytes(output.toPath());
            for (int i = 0; i < bytes.length - 30; i++) {
                if (bytes[i] != 0x50 || bytes[i+1] != 0x4b || bytes[i+2] != 3 || bytes[i+3] != 4) continue;
                int names = u16(bytes,i+26), extra = u16(bytes,i+28);
                String name = new String(bytes, i+30, names, StandardCharsets.UTF_8);
                if (name.equals("resources.arsc")) assertEquals(0, (i + 30 + names + extra) % 4);
                if (name.endsWith(".so")) assertEquals(0, (i + 30 + names + extra) % 16384);
            }
        }
    }
    private int u16(byte[] b, int i) { return (b[i] & 255) | (b[i+1] & 255) << 8; }

    @Test public void replacesRequestedIconAndRejectsMissingIcon() throws Exception {
        File input = new File(temp, "input.zip"), output = new File(temp, "output.zip");
        try (ZipOutputStream zip = new ZipOutputStream(new FileOutputStream(input))) {
            for (String name : List.of(ApkPatcher.BUNDLE, "res/icon.xml", "res/other.xml")) {
                zip.putNextEntry(new ZipEntry(name)); zip.write(name.getBytes(StandardCharsets.UTF_8)); zip.closeEntry();
            }
        }
        ApkPatcher.rewrite(input, output, () -> new ByteArrayInputStream(new byte[]{1}), null, null, Map.of("res/icon.xml", new byte[]{2}));
        try (ZipFile zip = new ZipFile(output)) {
            assertArrayEquals(new byte[]{2}, zip.getInputStream(zip.getEntry("res/icon.xml")).readAllBytes());
            assertEquals("res/other.xml", new String(zip.getInputStream(zip.getEntry("res/other.xml")).readAllBytes(), StandardCharsets.UTF_8));
        }
        try {
            ApkPatcher.rewrite(input, output, () -> new ByteArrayInputStream(new byte[]{1}), null, null, Map.of("res/missing.xml", new byte[]{2}));
            fail("must reject a missing icon");
        } catch (IOException expected) { assertTrue(expected.getMessage().contains("icon")); }
    }

    @Test public void replacesBothNativeFilesWhenProvided() throws Exception {
        File input = new File(temp, "input.zip"), output = new File(temp, "output.zip");
        try (ZipOutputStream zip = new ZipOutputStream(new FileOutputStream(input))) {
            for (String name : List.of(ApkPatcher.BUNDLE, "classes.dex", "classes2.dex")) {
                zip.putNextEntry(new ZipEntry(name)); zip.write(name.getBytes(StandardCharsets.UTF_8)); zip.closeEntry();
            }
        }
        ApkPatcher.rewrite(input, output, () -> new ByteArrayInputStream(new byte[]{1}),
            () -> new ByteArrayInputStream(new byte[]{2}), () -> new ByteArrayInputStream(new byte[]{3}));
        try (ZipFile zip = new ZipFile(output)) {
            assertArrayEquals(new byte[]{3}, zip.getInputStream(zip.getEntry("classes.dex")).readAllBytes());
            assertArrayEquals(new byte[]{2}, zip.getInputStream(zip.getEntry("classes2.dex")).readAllBytes());
        }
    }

    @Test public void addsExtraDexOnlyToSupportedLayout() throws Exception {
        for (int layout = 0; layout < 3; layout++) {
            File input = new File(temp, "input" + layout + ".zip"), output = new File(temp, "output" + layout + ".zip");
            try (ZipOutputStream zip = new ZipOutputStream(new FileOutputStream(input))) {
                List<String> names = new ArrayList<>(List.of(ApkPatcher.BUNDLE, "classes.dex", "classes2.dex"));
                if (layout != 1) names.add("classes3.dex");
                if (layout == 2) names.add("classes4.dex");
                for (String name : names) {
                    zip.putNextEntry(new ZipEntry(name)); zip.write(name.getBytes(StandardCharsets.UTF_8)); zip.closeEntry();
                }
            }
            try {
                ApkPatcher.rewrite(input, output, () -> new ByteArrayInputStream(new byte[]{1}),
                    () -> new ByteArrayInputStream(new byte[]{2}), () -> new ByteArrayInputStream(new byte[]{3}),
                    () -> new ByteArrayInputStream(new byte[]{4}), Map.of(), false);
                if (layout != 0) fail("must reject unsupported DEX layout");
                try (ZipFile zip = new ZipFile(output)) {
                    assertArrayEquals(new byte[]{4}, zip.getInputStream(zip.getEntry("classes4.dex")).readAllBytes());
                    assertEquals("classes3.dex", new String(zip.getInputStream(zip.getEntry("classes3.dex")).readAllBytes(), StandardCharsets.UTF_8));
                }
            } catch (IOException expected) {
                if (layout == 0) throw expected;
                assertTrue(expected.getMessage().contains("DEX layout"));
            }
        }
    }

    @Test public void signsAndVerifiesAllThreeModsAgainstOfficialRelease() throws Exception {
        String apkPath = System.getenv("PLURAL_STAR_APK");
        Assume.assumeTrue("Set PLURAL_STAR_APK to run real-release integration", apkPath != null);
        File source = new File(apkPath);
        File assets = new File("src/main/assets/payloads");
        var provenance = new org.json.JSONObject(new String(Files.readAllBytes(new File(assets, "provenance.json").toPath()), StandardCharsets.UTF_8));
        String expectedHash = provenance.getString("supported_apk_sha256");
        assertEquals(expectedHash, ApkPatcher.sha256(source));
        CompatibilityPack pack = null;
        if (System.getenv("PLURAL_STAR_BASE") != null) {
            File archive = new File("../.work/compat-release/compat-" + expectedHash + ".zip");
            pack = CompatibilityPack.read(archive, expectedHash, provenance.getString("version"));
            assertEquals(provenance.getString("runtime"), pack.info.getString("runtime"));
        }
        final CompatibilityPack matching = pack;
        File store = new File(temp, "test.jks");
        Process p = new ProcessBuilder(System.getProperty("java.home") + "/bin/keytool", "-genkeypair", "-alias", "test", "-keystore", store.toString(), "-storepass", "test-password", "-keypass", "test-password", "-keyalg", "RSA", "-keysize", "2048", "-dname", "CN=Test", "-validity", "3650").redirectErrorStream(true).start();
        p.getInputStream().readAllBytes(); assertEquals(0, p.waitFor());
        KeyStore keys = KeyStore.getInstance("PKCS12");
        try (InputStream in = new FileInputStream(store)) { keys.load(in, "test-password".toCharArray()); }
        var signer = new ApkSigner.SignerConfig.Builder("test", (PrivateKey) keys.getKey("test", "test-password".toCharArray()), List.of((X509Certificate) keys.getCertificate("test"))).build();
        for (String variant : matching == null ? List.of("wallpaper", "storage", "wallpaper-storage") : List.of("wallpaper-storage")) {
            File bundle = new File(assets, variant + ".bundle"), output = new File(temp, variant + ".apk");
            assertTrue(bundle.isFile());
            File nativeCode = new File(assets, variant + ".dex");
            boolean fromPack = matching != null && variant.equals("wallpaper-storage");
            ApkPatcher.patch(source, output, expectedHash,
                () -> fromPack ? matching.open("wallpaper-storage.bundle") : new FileInputStream(bundle),
                () -> fromPack ? matching.open("wallpaper-storage.dex") : new FileInputStream(nativeCode),
                fromPack ? () -> matching.open("primary.dex") : null,
                fromPack && matching.info.getJSONObject("files").has("extra.dex") ? () -> matching.open("extra.dex") : null,
                Map.of(), true, signer, note -> {});
            ApkVerifier.Result verification = new ApkVerifier.Builder(output).setMinCheckedPlatformVersion(24).build().verify();
            assertTrue(verification.getErrors().toString(), verification.isVerified());
            // A source build is unsigned until the patcher signs it on the device.
            UpdateTrust.checkSigner(output, new byte[][]{keys.getCertificate("test").getEncoded()});
            assertThrows(IOException.class, () -> UpdateTrust.checkSigner(output, new byte[][]{new byte[]{1,2,3}}));
            assertThrows(IOException.class, () -> UpdateTrust.checkSigner(output, null));
            try (ZipFile before = new ZipFile(source); ZipFile after = new ZipFile(output)) {
                Enumeration<? extends ZipEntry> entries = before.entries();
                while (entries.hasMoreElements()) {
                    ZipEntry e = entries.nextElement();
                    if (e.getName().equals(ApkPatcher.BUNDLE) || e.getName().equals("classes2.dex") || fromPack && e.getName().equals("classes.dex") || ApkPatcher.signatureEntry(e.getName())) continue;
                    assertNotNull(e.getName(), after.getEntry(e.getName()));
                    byte[] original = before.getInputStream(e).readAllBytes();
                    assertArrayEquals(e.getName(), e.getName().equals("AndroidManifest.xml") ? MusicManifest.addService(original) : original, after.getInputStream(after.getEntry(e.getName())).readAllBytes());
                }
                assertArrayEquals(Files.readAllBytes(bundle.toPath()), after.getInputStream(after.getEntry(ApkPatcher.BUNDLE)).readAllBytes());
                assertArrayEquals(Files.readAllBytes(nativeCode.toPath()), after.getInputStream(after.getEntry("classes2.dex")).readAllBytes());
                if (fromPack) {
                    assertArrayEquals(matching.open("primary.dex").readAllBytes(), after.getInputStream(after.getEntry("classes.dex")).readAllBytes());
                    if (matching.info.getJSONObject("files").has("extra.dex"))
                        assertArrayEquals(matching.open("extra.dex").readAllBytes(), after.getInputStream(after.getEntry("classes4.dex")).readAllBytes());
                }
                assertArrayEquals(new byte[]{1}, after.getInputStream(after.getEntry(ApkPatcher.PATCHER_MANAGED)).readAllBytes());
            }
        }
    }
}
