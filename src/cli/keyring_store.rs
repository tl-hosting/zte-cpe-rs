use anyhow::{Result, anyhow, ensure};
use keyring::v1::{Entry, Error};
use zeroize::{Zeroize, Zeroizing};

use super::args::{Cli, Model};
use super::output::ok;
use super::password::validate;

const SERVICE: &str = "zte-cpe-rs";

/// Match the router client's URL normalization and keep different router
/// models and base paths in separate credential entries.
fn account(model: Model, url: &str) -> Result<String> {
    let mut target = reqwest::Url::parse(url).map_err(|_| anyhow!("invalid router URL"))?;
    ensure!(
        matches!(target.scheme(), "http" | "https")
            && target.host().is_some()
            && target.username().is_empty()
            && target.password().is_none()
            && target.query().is_none()
            && target.fragment().is_none(),
        "expected an HTTP(S) router URL without credentials, query or fragment"
    );
    ensure!(
        model != Model::G5ts || target.scheme() == "https",
        "G5TS keyring entries require an HTTPS URL"
    );
    if !target.path().ends_with('/') {
        let path = format!("{}/", target.path());
        target.set_path(&path);
    }
    Ok(format!("{model}:{target}"))
}

fn entry(cli: &Cli) -> Result<Entry> {
    Entry::new(SERVICE, &account(cli.model, &cli.url)?).map_err(keyring_error)
}

fn keyring_error(error: Error) -> anyhow::Error {
    // Backend errors may include secret data. Only report fixed messages.
    match error {
        Error::NoEntry => anyhow!("no stored password for this router; run keyring-store"),
        Error::NoDefaultStore => {
            anyhow!("no system credential store available; check your desktop session")
        }
        Error::NoStorageAccess(_) => {
            anyhow!("cannot access the system credential store; unlock it and try again")
        }
        Error::Ambiguous(_) => {
            anyhow!("multiple matching keyring entries; resolve them in your credential manager")
        }
        Error::BadEncoding(mut bytes) | Error::BadDataFormat(mut bytes, _) => {
            bytes.zeroize();
            anyhow!("stored credential is not valid password data")
        }
        Error::TooLong(_, _) | Error::Invalid(_, _) => {
            anyhow!("the credential store rejected the entry or password")
        }
        _ => anyhow!("system credential store operation failed"),
    }
}

pub(super) fn read(cli: &Cli) -> Result<Zeroizing<String>> {
    let password = entry(cli)?.get_password().map_err(keyring_error)?;
    validate(Zeroizing::new(password))
}

pub(super) fn store(cli: &mut Cli) -> Result<()> {
    ensure!(!cli.keyring, "keyring-store requires a new password");
    if let Some(password) = cli.password.take() {
        // This is a new command, so no compatibility requirement for the
        // deprecated password argument.
        drop(Zeroizing::new(password));
        anyhow::bail!("use a hidden prompt, --password-stdin or --password-env for keyring-store");
    }
    let entry = entry(cli)?;
    let password = cli.read_password()?;
    entry.set_password(&password).map_err(keyring_error)?;
    ok()
}

pub(super) fn delete(cli: &Cli) -> Result<()> {
    ensure!(
        !cli.keyring && cli.password.is_none() && !cli.password_stdin && cli.password_env.is_none(),
        "keyring-delete does not take a password option"
    );
    entry(cli)?.delete_credential().map_err(keyring_error)?;
    ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;

    fn parse(extra: &[&str]) -> Result<Cli, clap::Error> {
        Cli::try_parse_from(
            ["zte", "--model", "g5ts", "--url", "https://router.invalid"]
                .into_iter()
                .chain(extra.iter().copied()),
        )
    }

    #[test]
    fn keyring_conflicts_with_other_password_sources() {
        assert!(parse(&["--keyring", "status"]).unwrap().keyring);
        assert!(parse(&["--keyring", "--password", "test", "status"]).is_err());
        assert!(parse(&["--keyring", "--password-stdin", "status"]).is_err());
        assert!(parse(&["--keyring", "--password-env", "TEST_VAR", "status"]).is_err());
    }

    #[test]
    fn account_is_scoped_to_normalized_router_base_and_model() {
        assert_eq!(
            account(Model::G5ts, "https://ROUTER.invalid:443").unwrap(),
            "g5ts:https://router.invalid/"
        );
        assert_eq!(
            account(Model::G5ts, "https://router.invalid:8443/device").unwrap(),
            "g5ts:https://router.invalid:8443/device/"
        );
        let g5ts = account(Model::G5ts, "https://router.invalid").unwrap();
        assert_ne!(
            g5ts,
            account(Model::Mf289f, "https://router.invalid").unwrap()
        );
        assert_ne!(
            g5ts,
            account(Model::G5ts, "https://router.invalid/other").unwrap()
        );
        assert_ne!(
            g5ts,
            account(Model::G5ts, "https://router.invalid:8443").unwrap()
        );
        assert!(account(Model::Mf289f, "http://router.invalid").is_ok());
    }

    #[test]
    fn rejects_urls_that_cannot_identify_a_router_safely() {
        for url in [
            "not a URL",
            "http://router.invalid",
            "https://user:password@router.invalid",
            "https://router.invalid/?token=test",
            "https://router.invalid/#fragment",
            "file:///tmp/router",
        ] {
            assert!(account(Model::G5ts, url).is_err());
        }
    }

    #[test]
    fn missing_and_invalid_credentials_have_safe_errors() {
        assert!(
            keyring_error(Error::NoEntry)
                .to_string()
                .contains("keyring-store")
        );
        let error = keyring_error(Error::BadEncoding(b"sensitive-test-data".to_vec()));
        assert!(!format!("{error:#}").contains("sensitive-test-data"));
        assert!(
            keyring_error(Error::NoDefaultStore)
                .to_string()
                .contains("credential store")
        );
    }

    #[test]
    fn rejects_inappropriate_password_options_before_accessing_the_store() {
        let mut cli = parse(&["--keyring", "keyring-store"]).unwrap();
        assert!(store(&mut cli).is_err());
        let mut cli = parse(&["--password", "test", "keyring-store"]).unwrap();
        assert!(store(&mut cli).is_err());
        assert!(cli.password.is_none());
        let cli = parse(&["--password-stdin", "keyring-delete"]).unwrap();
        assert!(delete(&cli).is_err());
        let cli = parse(&["--keyring", "keyring-delete"]).unwrap();
        assert!(delete(&cli).is_err());
    }
}
