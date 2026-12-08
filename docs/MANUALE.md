# Owen in cinque minuti

[Read in English](GUIDE.md)

Vuoi aggiungere un pulsante a un’app, correggere un errore o verificare una scena WebGL.
Puoi chiedere a Claude Code o a Codex di affidare una parte del lavoro a Owen.
Il Mac esegue il lavoro in una copia del progetto. Tu e l’assistente potete vedere
le modifiche prima che entrino nel progetto vero.

## Chi fa cosa

| Chi | Cosa fa |
|---|---|
| **Tu** | Decidi cosa vuoi ottenere e quali comportamenti ti aspetti. |
| **Il supervisor** (Claude Code o Codex) | Trasforma la richiesta in un compito chiaro. Quando arriva il risultato, controlla il codice e i test. |
| **Owen** | Prepara la copia del progetto, avvia il worker locale, esegue i controlli concordati e restituisce una patch. |
| **Il worker locale** | Legge il progetto e decide come scrivere il codice e i test. |
| **Il lab** | Prova nuove combinazioni di strumenti e modelli su compiti confrontabili. Può proporre un nuovo profilo. |

Una **patch** è l’elenco delle modifiche proposte: quali file cambiano e quali righe
vengono aggiunte o tolte. Il progetto conserva le sue normali istruzioni di sviluppo.
È il supervisor a sapere come chiamare Owen.

## Il primo compito

Immagina che un’app mostri una pagina bianca quando una ricerca non trova risultati.
Puoi dire all’assistente:

> Affida a Owen questa modifica. Quando la ricerca restituisce zero risultati,
> mostra «Nessun risultato». Se la ricerca trova qualcosa, la lista deve funzionare
> come prima. Chiedi al worker di coprire entrambi i casi con i test. Fammi vedere la
> patch e le verifiche prima di applicarla.

Questa richiesta dice **cosa deve succedere** e **come riconoscere un buon risultato**.
Lascia al worker il modo in cui arrivarci. Se per preparare il compito stai già
scrivendo gli algoritmi, i frammenti di codice e i test esatti, fermati e rivaluta
se la delega conviene.

Il percorso è questo:

1. Il supervisor sceglie il repository, cioè la cartella del progetto gestita da Git.
   Il progetto deve avere almeno un commit e il suo contenuto deve corrispondere a
   quel commit. Owen prepara la copia da quella versione.
2. Il supervisor invia obiettivo, contesto essenziale, vincoli e controlli da eseguire.
   Il comando restituisce un ID per ritrovare quel lavoro.
3. Il worker scrive la modifica e i test nella copia. Il motore esegue i controlli
   indicati nella richiesta, oppure quelli già configurati per il progetto, poi li
   ripete su una copia nuova con la sola patch applicata: niente di rimasto nella
   copia del worker può far sembrare verde il risultato.
4. Il supervisor legge la patch, controlla che risolva il problema e valuta le verifiche.
   Può chiederti un chiarimento, respingere la patch o approvarla. Applicarla è un
   passaggio separato e il motore ricontrolla la versione di partenza del progetto.

### Dal terminale

Se usi Claude o Codex, puoi lasciare a loro questi passaggi. Se vuoi seguire il lavoro
tu stesso, il comando installato è `owen`:

| Comando | Quando usarlo |
|---|---|
| `owen contract` | Per sapere quali richieste e risultati supporta la versione che stai usando. |
| `owen doctor` | Per controllare gli strumenti disponibili e il profilo attivo. |
| `owen submit --repo PERCORSO --request FILE.json` | Per avviare un lavoro in background e ricevere l’ID. |
| `owen list --watch` o `owen watch ID` | Per seguire la lista dei lavori o vederne uno in dettaglio. |
| `owen status ID` o `owen wait ID` | Per leggere lo stato o aspettare la fine. |
| `owen checkpoint ID` | Per fermare il worker al prossimo punto sicuro senza perdere il lavoro. |
| `owen continue ID --note "..."` | Per riprendere un lavoro fermo nella stessa sessione del worker, con una nota. |
| `owen cancel ID` | Per chiedere di fermare quel lavoro, anche se sta ancora aspettando. |

`FILE.json` contiene la richiesta. Puoi tenerlo fuori dal repository. Ecco un esempio
per un progetto Python con test nella cartella `tests`. Usa il comando di test del
progetto su cui stai lavorando:

```json
{
  "goal": "Mostra il messaggio Nessun risultato quando la ricerca non trova elementi.",
  "acceptance": "Il messaggio compare con zero risultati. La lista appare come prima quando ci sono risultati. I test coprono entrambi i casi.",
  "checks": ["python3 -B -m unittest discover -s tests -q"]
}
```

Leggi lo stato così:

- **`queued` o `waiting_for_resource`**: il compito è stato ricevuto. Se lo slot è
  occupato, il motore gestisce l’attesa.
- **`running`, `checking` o `verifying`**: il worker è al lavoro, oppure il motore
  sta eseguendo i controlli, prima nella copia del worker e poi su una copia nuova.
- **`awaiting_review`**: è il momento di leggere il risultato. Apri la patch indicata
  in `artifacts.patch` e verifica che contenga la modifica richiesta. I test possono
  essere verdi anche se la patch è vuota.
- **`checkpoint`**: il worker si è fermato prima di finire, perché è scaduto il tempo,
  perché l’hai chiesto tu o perché la copia nuova non ha confermato i controlli. Non si
  perde niente: copia, patch e sessione del worker restano. Leggi `stop_reason` e
  `reason`, poi riprendi con `owen continue ID --note "..."` o chiudi con `owen cancel ID`.
- **`needs_input`**: il worker ha fatto una domanda; rispondi con
  `owen continue ID --note "..."`.
- **`failed` o `interrupted`**: leggi la causa, poi decidi se riformulare la richiesta.

Quando la patch è stata verificata, il supervisor può registrare la review con
`owen review ID --decision approve --note "Motivo dell’approvazione"` e applicarla
con `owen apply ID`. Sostituisci sempre `ID` con quello del compito che hai seguito.

## Se il Mac sta già facendo un render

Un render crea immagini o fotogrammi. Usa spesso la GPU, lo stesso componente del
Mac che aiuta a far girare il modello. Se il render è gestito da Owen, il motore
gli assegna lo stesso slot usato dai task e dai benchmark. Chi lancia il lavoro
può seguire lo stato senza gestire il lock.

La versione con la coda ordinata fa così: se un render è già partito, continua.
Quando finisce, i lavori ordinari e i render ancora in attesa partono in ordine
di arrivo. Un test del lab in attesa passa dopo di loro. Un test già partito
mantiene il proprio slot. Controlla alla voce `scheduling.order` di
`owen contract` quale regola usa il binario installato.

Un programma aperto direttamente sul Mac può usare la GPU per conto suo. Se accade
durante una prova, il lab deve tenere conto dell’interferenza e cercare una finestra
tranquilla per ripeterla.

## Il lab è per chi prova strumenti nuovi

Nel lavoro di tutti i giorni basta il profilo impostato in Owen. Il profilo
mette insieme il **modello** che genera il testo, il **runtime** che fa girare il
modello e l’**harness**, cioè il programma che consente al worker di leggere file,
scrivere codice e usare il terminale.

Quando esce qualcosa di nuovo, il lab può provarlo sugli stessi compiti usati per
il profilo attivo. Usa il binario installato, così i test aspettano lo stesso slot
dei lavori ordinari. Il risultato del lab è un rapporto: quanto funziona la patch,
quanto ci ha messo il worker e quanta memoria e quanti token sono stati misurati.
I **token** sono pezzi di testo che il modello legge o produce. Un valore mancante
significa che la misura è sconosciuta.

Per capire se delegare conviene, confronta lo stesso compito svolto direttamente
dal supervisor e svolto con il worker. Conta anche preparazione, tentativi e review,
fino a una patch accettata. Una proposta del lab diventa il profilo di tutti i giorni
solo dopo una decisione esplicita.

Per l’uso avanzato, vedi il [contratto completo](CONTRACT.md). La guida alle prove
è nel README di Owen Lab, nel repository separato `owen-lab`.
