# Caldera Plugin: Builder

The Builder plugin enables Caldera to dynamically compile code segments into payloads that can be executed as abilities 
by implants.

### Installation:

Install the required docker components with the following command:
```Bash
sudo ./install.sh
```

### Dependencies/Requirements:
1. Docker
2. docker-py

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

### Folders

The user who runs Caldera needs write access to `plugins/builder/build` and `plugins/builder/payloads`. If they belong to
another user, for example after a run with `sudo`, the server log shows how to repair them, and no ability is built until
then.

The first start downloads the docker images of all environments in `conf/environments.yml`. They need several gigabytes,
and the server answers only after that.

The output of a build becomes a payload if the build command ends with exit code 0. Otherwise the server log shows the
exit code, and there is no payload.

Keep no files of your own in `plugins/builder/build`: what looks like the folder of an earlier build is removed when the
server starts.

Payloads have to be regular files. Links in `plugins/builder/payloads` are removed when the server starts, and the server
log shows where they led to.

