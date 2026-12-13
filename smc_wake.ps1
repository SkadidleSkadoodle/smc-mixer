# The recognizer behind smc_wake.py: Windows' offline speech engine, listening only for "hey Claude" and lookalikes.
# One line in: base64 of 16 kHz 16-bit mono sound. One line out: wake|foil|none, the confidence (0-1) and the words.
# Ends when the bridge closes its input.
Add-Type -AssemblyName System.Speech
$S = 'System.Speech.Recognition'
$e = New-Object "$S.SpeechRecognitionEngine"([Globalization.CultureInfo]'en-US')
function Add-Phrases($name, [string[]]$phrases) {
    foreach ($more in $false, $true) {          # alone, or with anything said right after it
        $c = New-Object "$S.Choices"; $c.Add($phrases)
        $b = New-Object "$S.GrammarBuilder"; $b.Culture = 'en-US'; $b.Append($c)
        if ($more) { $b.AppendWildcard() }
        $g = New-Object "$S.Grammar"($b); $g.Name = $name; $e.LoadGrammar($g)
    }
}
Add-Phrases 'wake' @('hey claude')
# without these it has to call everything "hey Claude"
Add-Phrases 'foil' @('hey clyde','hey cloud','hey google','hey there','hey can you','hey you','hey what','hey man','hey guys','hey close','hey look',
    'hey chloe','okay','okay so','claude','a cloud','the cloud','today','play','they called','he called','hey paul','hey carl','hey bro','I could','hate cloud')
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, 'Sixteen', 'Mono')
[Console]::Out.WriteLine('ready')
while ($null -ne ($line = [Console]::In.ReadLine())) {
    $r = $null
    try {
        $e.SetInputToAudioStream((New-Object IO.MemoryStream(, [Convert]::FromBase64String($line))), $fmt)
        $r = $e.Recognize()
    } catch {}
    if ($r) { [Console]::Out.WriteLine([string]::Format([Globalization.CultureInfo]::InvariantCulture, '{0}|{1:0.00}|{2}', $r.Grammar.Name, $r.Confidence, $r.Text)) }
    else { [Console]::Out.WriteLine('none|0|') }
}
