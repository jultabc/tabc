//! How a command ends when it does not do what was asked.

/// The exit codes besides 0: the request failed or was refused; and it was not made, because
/// something given is missing or wrong, or tabd would refuse it again.
pub const FAILED: u8 = 1;
pub const REFUSED: u8 = 2;

/// What is said on standard error.
#[derive(Debug, PartialEq)]
pub enum Said {
    /// Nothing: standard output has it.
    Nothing,
    /// A line that is printed after the name of the command.
    OfCommand(String),
    /// A line that is printed as it is.
    AsIs(String),
}

#[derive(Debug, PartialEq)]
pub struct Ending {
    pub code: u8,
    pub said: Said,
}

impl Ending {
    /// Ends with this code; what there is to say was printed.
    pub fn said(code: u8) -> Ending {
        let said = Said::Nothing;
        Ending { code, said }
    }

    /// Ends with this code and says why.
    pub fn because(code: u8, why: impl Into<String>) -> Ending {
        let said = Said::OfCommand(why.into());
        Ending { code, said }
    }

    /// Ends with this code and this line.
    pub fn line(code: u8, line: impl Into<String>) -> Ending {
        let said = Said::AsIs(line.into());
        Ending { code, said }
    }
}
