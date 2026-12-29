use std::{env, fs, path::PathBuf, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=launcher.rc");
    println!("cargo:rerun-if-changed=claude.ico");
    let out = PathBuf::from(env::var_os("OUT_DIR").unwrap()).join("launcher.res");
    let kits = PathBuf::from(env::var_os("ProgramFiles(x86)").unwrap_or_default())
        .join(r"Windows Kits\10\bin");
    let rc = fs::read_dir(kits)
        .into_iter()
        .flatten()
        .filter_map(Result::ok)
        .map(|d| d.path().join(r"x64\rc.exe"))
        .filter(|p| p.is_file())
        .max()
        .unwrap_or_else(|| PathBuf::from("rc.exe"));
    let result = Command::new(rc)
        .args(["/nologo", "/fo"])
        .arg(&out)
        .arg("launcher.rc")
        .status()
        .expect("Install the Windows SDK resource compiler");
    assert!(result.success(), "Failed to embed whale icon");
    println!("cargo:rustc-link-arg-bin=tg-launcher={}", out.display());
}
