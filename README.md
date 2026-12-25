# Caldera Plugin: Builder

The Builder plugin enables Caldera to dynamically compile code segments into payloads that can be executed as abilities 
by implants.

### Installation:

On Ubuntu or Kali (amd64), install the required docker components with the following command in the folder of the plugin.
It first removes the docker packages of the system, such as `docker.io`,
and it goes on when a later step fails, so check `install_log.txt` afterwards. On other systems, install Docker yourself.
```Bash
sudo ./install.sh
```

Then install the Python package in the Caldera directory:
```Bash
pip3 install -r plugins/builder/requirements.txt
```

The plugin is not enabled by default. To enable it, stop Caldera, add `- builder` to the `plugins` list in `conf/local.yml`
(`conf/default.yml` if you start the server with `--insecure`), and start Caldera again. Docker has to run by then, and the
user who runs Caldera needs access to it. Otherwise the server starts without the plugin, and its log shows an error.

### Dependencies/Requirements:
1. Docker
2. Docker Python SDK (the package `docker`, not the older `docker-py`)

### Sample Ability

The following ability will compile the HelloWorld.exe executable, copy it to the machine running the agent, and execute
it using either cmd or PowerShell.

```yaml
---

- id: 096a4e60-e761-4c16-891a-3dc4eff02e74
  name: C# Hello World
  description: Dynamically compile HelloWorld.exe
  tactic: execution
  technique:
    attack_id: T1059
    name: Command-Line Interface
  platforms:
    windows:
      psh,cmd:
        build_target: HelloWorld.exe
        language: csharp
        code: |
          using System;

          namespace HelloWorld
          {
              class Program
              {
                  static void Main(string[] args)
                  {
                      Console.WriteLine("Hello World!");
                  }
              }
          }
```

DLL dependencies can be added by declaring a `payloads` list beside `code`. At the root of the ability the list has no
effect. The files have to be in a `payloads` folder. A single file needs a list too: `payloads: [name.dll]`.

### Names

`build_target` and the names of DLL files and Go modules in `payloads` have to be plain file names. Such a name has only
letters, digits and `.`, `_`, `-`, `+` or `@`, and it begins with a letter, a digit, `_` or one dot. The letters can be of
any script, with their accents and vowel signs. `error.log` is the log of the build, so it cannot be a `build_target`.

The plugin builds an ability that has a `language` and `code`, both as texts. An ability with another kind of value there,
with another name, with a DLL file or Go module that is not there, or with `payloads` that are not a list of names, is not
built, and the server log shows why. An operation skips such an ability and goes on. If the ability has a `command` of its
own, the agent still runs that command, but without the built file.

Give every ability a `build_target` of its own, and every system too if an ability has programs for several. Only the
shells of one entry, as `psh,cmd` above, can share one. All programs are in one folder, so with the same `build_target` the
program that was built last takes the place of the other one, and all their agents get it. The server log then shows a
warning with both abilities, and neither is built again until one of them is changed.

### Changes

The plugin builds an ability when an operation needs it for the first time, and again after a change of its `code`,
`language`, `build_target` or `payloads`, of the content of a DLL file or Go module, or of its environment in
`conf/environments.yml`. It also does so if the program in `plugins/builder/payloads` is gone or is another one than it has
built, so a program that you replace by hand, for example with a signed copy, does not stay. Agents do not get the program
from before a change, also if the changed ability cannot be built. The only exception is a new `language` without an
environment, see below.

After a build the `payloads` have the program in place of the Go modules, and `go_modules` in the `additional_info` keeps
the names of the modules for the next build. To use other modules, add all of them to `payloads`. To use none any more,
make `go_modules` empty in the file of the ability or through the API. Who changes an ability through the API has to send
its `additional_info` back too.

If no environment has the `language` of an ability, the server log shows a warning, and an operation skips the ability
unless it has a `command` of its own. Caldera asks the plugin only about languages that it knew at the start of the server.
So start the server again after you gave an ability such a language, or after you added one to `conf/environments.yml`.
Until then there is no warning, and agents still get the program of an ability that was built with its earlier language.

The plugin knows after a new start only of builds that are noted in the file of the ability. Saving the ability in the
editor writes that note. Use the ability once more right before you save it: Caldera reads a changed file again after some
time, and with it the note from before the last build. Without the note the ability is built once more after every start.

Earlier versions did not note what they had built, so their abilities are built once more after every start too, until you
save them in this way. Only those in Go keep their programs until you change the ability. Those versions did not keep the
names of Go modules either, so add them to `payloads` again before you change such an ability.

### Folders

The user who runs Caldera needs write access to `plugins/builder/build` and `plugins/builder/payloads`. If they belong to
another user, for example after a run with `sudo`, the server log shows how to repair them, and no ability is built until
then.

The first start downloads the docker images of all environments in `conf/environments.yml`. They need several gigabytes,
and the server answers only after that.

The output of a build becomes a payload if the build command ends with exit code 0. Otherwise the server log shows the
exit code, and there is no payload. An ability without a command of its own then gives no step.

Keep no files of your own in `plugins/builder/build`: what looks like the folder of an earlier build is removed when the
server starts.

Payloads have to be regular files. Links in `plugins/builder/payloads` are removed when the server starts, and the server
log shows where they led to.

