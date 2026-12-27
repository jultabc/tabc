//! Reading a command line by a table of options, with the rules of Python's `argparse`.
//!
//! An option may be shortened as long as one name fits; its value follows it or stands after `=`.
//! A word fills the next place that is free. One rule differs: a value that starts with `-` is
//! taken, unless it is the name of an option.

use std::str::FromStr;
use tabc_core::number::whole_number;
use tabc_core::text::strip;

/// What an option or a place takes.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Takes {
    /// Nothing: the option is there or not.
    Nothing,
    /// Any text. An option may be given several times.
    Text,
    /// Any text, or nothing: then its value is empty.
    TextOrNothing,
    /// A whole number.
    Number,
    /// A number, perhaps with a point.
    Decimal,
    /// One of these words.
    OneOf(&'static [&'static str]),
}

/// One option, or one place for a word when its name does not start with `-`.
#[derive(Debug)]
pub struct Slot {
    pub name: &'static str,
    pub takes: Takes,
    pub required: bool,
    /// The value when none is given.
    pub usual: Option<&'static str>,
    pub help: &'static str,
}

impl Slot {
    fn is_place(&self) -> bool {
        !self.name.starts_with('-')
    }
}

const HELP: [&str; 2] = ["-h", "--help"];
const DIVIDER: &str = "--";

/// What was given for each slot, checked.
#[derive(Debug, Default)]
pub struct Given(Vec<(&'static str, String)>);

impl Given {
    /// The value of a slot, the last one when there are several; `None` when it was not given and has no usual value.
    pub fn get(&self, name: &str) -> Option<&str> {
        self.last_of(&[name])
    }

    /// The value given last for any of these slots.
    pub fn last_of(&self, names: &[&str]) -> Option<&str> {
        let mut values = self.0.iter().rev().filter(|(n, _)| names.contains(n));
        values.next().map(|(_, value)| value.as_str())
    }

    /// Every value of a slot, in the order given.
    pub fn all(&self, name: &str) -> Vec<&str> {
        let given = self.0.iter().filter(|(n, _)| *n == name);
        given.map(|(_, value)| value.as_str()).collect()
    }

    /// The value of a slot; empty when it was not given and has no usual one.
    pub fn text(&self, name: &str) -> &str {
        self.get(name).unwrap_or_default()
    }

    /// The value of a slot that takes a number and always has one, in the type it is used in.
    pub fn number<T: FromStr>(&self, name: &str) -> Option<T> {
        self.text(name).parse().ok()
    }

    pub fn has(&self, name: &str) -> bool {
        self.get(name).is_some()
    }
}

/// What the arguments of a command ask for.
#[derive(Debug)]
pub enum Asked {
    Help,
    Run(Given),
}

/// What one argument is, seen alone.
enum Kind<'a> {
    Word,
    Divider,
    Help,
    Option(&'static Slot, Option<&'a str>),
    /// Looks like an option but is none of this command, or fits several; says which.
    NotOne(String),
}

/// Takes the slots of a command and the arguments after its name. The error is a sentence for the
/// user.
pub fn read(slots: &'static [Slot], args: &[String]) -> Result<Asked, String> {
    let mut reading = Reading {
        slots,
        places: slots.iter().filter(|slot| slot.is_place()).collect(),
        kinds: kinds(slots, args),
        args,
        given: Given::default(),
        unknown: Vec::new(),
    };
    let done = reading.all()?;
    match done {
        true => Ok(Asked::Help),
        false => reading.finish().map(Asked::Run),
    }
}

/// Each argument seen alone; after the divider every one is a word.
fn kinds<'a>(slots: &'static [Slot], args: &'a [String]) -> Vec<Kind<'a>> {
    let mut only_words = false;
    let kind = |arg: &'a String| {
        if only_words {
            return Kind::Word;
        }
        only_words = arg == DIVIDER;
        match only_words {
            true => Kind::Divider,
            false => kind(slots, arg),
        }
    };
    args.iter().map(kind).collect()
}

fn kind<'a>(slots: &'static [Slot], arg: &'a str) -> Kind<'a> {
    if !arg.starts_with('-') || arg == "-" {
        return Kind::Word;
    }
    let (name, joined) = match arg.split_once('=') {
        Some((name, value)) => (name, Some(value)),
        None => (arg, None),
    };
    let mut fitting = Vec::new();
    for slot in slots.iter().filter(|slot| !slot.is_place()) {
        if slot.name == name {
            return Kind::Option(slot, joined);
        }
        if name.starts_with("--") && slot.name.starts_with(name) {
            fitting.push((slot.name, Kind::Option(slot, joined)));
        }
    }
    let [short, long] = HELP;
    if arg == long
        || arg
            .strip_prefix(short)
            .is_some_and(|more| more.chars().all(|c| c == 'h'))
    {
        return Kind::Help;
    }
    if name.starts_with("--") && long.starts_with(name) {
        fitting.push((long, Kind::Help));
    }
    match fitting.len() {
        0 if is_negative(arg) || arg.contains(' ') => Kind::Word,
        0 => Kind::NotOne(format!("unrecognized arguments: {arg}")),
        1 => match (fitting.remove(0), joined) {
            ((_, Kind::Help), Some(_)) => Kind::NotOne(format!("argument {long}: takes no value")),
            ((_, kind), _) => kind,
        },
        _ => {
            let names: Vec<&str> = fitting.iter().map(|(name, _)| *name).collect();
            Kind::NotOne(format!(
                "ambiguous option: {arg} could be {}",
                names.join(", ")
            ))
        }
    }
}

/// Whether text is a negative number written with digits and at most one point.
fn is_negative(text: &str) -> bool {
    let digits = |part: &str| part.bytes().all(|b| b.is_ascii_digit());
    match text[1..].split_once('.') {
        Some((whole, part)) => digits(whole) && digits(part) && !part.is_empty(),
        None => digits(&text[1..]) && text.len() > 1,
    }
}

struct Reading<'a> {
    slots: &'static [Slot],
    /// The places that are still free, in order.
    places: Vec<&'static Slot>,
    kinds: Vec<Kind<'a>>,
    args: &'a [String],
    given: Given,
    /// What belongs nowhere.
    unknown: Vec<String>,
}

impl Reading<'_> {
    /// Reads every argument; true when help is asked for.
    fn all(&mut self) -> Result<bool, String> {
        let mut at = 0;
        while at < self.args.len() {
            at = match &self.kinds[at] {
                Kind::Help => return Ok(true),
                Kind::Option(slot, joined) => {
                    let (slot, joined) = (*slot, joined.map(String::from));
                    self.option(slot, joined, at)?
                }
                Kind::NotOne(why) => {
                    self.unknown.push(why.clone());
                    at + 1
                }
                Kind::Word | Kind::Divider => self.words(at)?,
            };
        }
        self.words(at)?;
        Ok(false)
    }

    /// Takes the option at `at`; returns where the next argument is.
    fn option(
        &mut self,
        slot: &'static Slot,
        joined: Option<String>,
        at: usize,
    ) -> Result<usize, String> {
        let name = slot.name;
        if slot.takes == Takes::Nothing {
            if joined.is_some() {
                return Err(format!("argument {name}: takes no value"));
            }
            self.put(slot, String::new())?;
            return Ok(at + 1);
        }
        let (value, next) = match joined {
            Some(value) => (Some(value), at + 1),
            None if slot.takes == Takes::TextOrNothing => {
                match matches!(self.kinds.get(at + 1), Some(Kind::Word)) {
                    true => (self.value_at(at + 1), at + 2),
                    false => (Some(String::new()), at + 1),
                }
            }
            None => (self.value_at(at + 1), at + 2),
        };
        self.put(
            slot,
            value.ok_or(format!("argument {name}: expected one argument"))?,
        )?;
        Ok(next)
    }

    /// The argument there as the value of an option: `None` when there is none, or when it is the
    /// divider or the name of an option.
    fn value_at(&self, at: usize) -> Option<String> {
        let arg = self.args.get(at)?;
        let name = arg.split_once('=').map_or(arg.as_str(), |(name, _)| name);
        let is_name = HELP.contains(&name) || self.slots.iter().any(|slot| slot.name == name);
        let taken = match self.kinds[at] {
            Kind::Word => true,
            Kind::Divider => false,
            _ => !is_name,
        };
        taken.then(|| arg.clone())
    }

    /// Fills the free places with the words from `at` on, up to the next option. A place that
    /// may stay empty stays so when no word is left for it. Returns where the next argument is.
    fn words(&mut self, mut at: usize) -> Result<usize, String> {
        while let Some(place) = self.places.first().copied() {
            at = self.after_divider(at);
            let word =
                matches!(self.kinds.get(at), Some(Kind::Word)).then(|| self.args[at].clone());
            match word {
                Some(word) => {
                    self.put(place, word)?;
                    at = self.after_divider(at + 1);
                }
                None if place.required => return Ok(at),
                None => {}
            }
            self.places.remove(0);
        }
        if matches!(self.kinds.get(at), Some(Kind::Divider)) {
            self.unknown
                .push(format!("unrecognized arguments: {DIVIDER}"));
            at += 1;
        }
        while matches!(self.kinds.get(at), Some(Kind::Word)) {
            self.unknown
                .push(format!("unrecognized arguments: {}", self.args[at]));
            at += 1;
        }
        Ok(at)
    }

    fn after_divider(&self, at: usize) -> usize {
        at + usize::from(matches!(self.kinds.get(at), Some(Kind::Divider)))
    }

    /// Checks a value and keeps it.
    fn put(&mut self, slot: &'static Slot, value: String) -> Result<(), String> {
        let name = slot.name;
        let value = match slot.takes {
            Takes::Nothing | Takes::Text | Takes::TextOrNothing => value,
            Takes::Number => whole_number(strip(&value))
                .ok_or(format!("argument {name}: not a whole number: {value:?}"))?
                .to_string(),
            Takes::Decimal => strip(&value)
                .parse::<f64>()
                .map_err(|_| format!("argument {name}: not a number: {value:?}"))?
                .to_string(),
            Takes::OneOf(words) if words.contains(&value.as_str()) => value,
            Takes::OneOf(words) => {
                let words = words.join(", ");
                return Err(format!("argument {name}: {value:?} is not one of {words}"));
            }
        };
        self.given.0.push((name, value));
        Ok(())
    }

    /// Checks that all required is there and nothing is left over; adds the usual values.
    fn finish(mut self) -> Result<Given, String> {
        let is_missing = |slot: &&Slot| slot.required && !self.given.has(slot.name);
        let missing: Vec<&str> = self
            .slots
            .iter()
            .filter(is_missing)
            .map(|s| s.name)
            .collect();
        if !missing.is_empty() {
            let missing = missing.join(", ");
            return Err(format!("the following arguments are required: {missing}"));
        }
        if let Some(first) = self.unknown.first() {
            return Err(first.clone());
        }
        for slot in self.slots {
            if let Some(usual) = slot.usual.filter(|_| !self.given.has(slot.name)) {
                self.given.0.push((slot.name, usual.to_string()));
            }
        }
        Ok(self.given)
    }
}
